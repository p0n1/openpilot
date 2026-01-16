#!/usr/bin/env python3
import os
import time
import shutil
import threading
from pathlib import Path
from openpilot.system.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog
from openpilot.system.loggerd.config import get_available_bytes, get_available_percent
from openpilot.system.loggerd.uploader import listdir_by_creation
from openpilot.system.loggerd.xattr_cache import getxattr

MIN_BYTES = 16 * 1024 * 1024 * 1024
MIN_PERCENT = 32

DELETE_LAST = ['boot', 'crash']

PRESERVE_ATTR_NAME = 'user.preserve'
PRESERVE_ATTR_VALUE = b'1'
PRESERVE_COUNT = 5

# If a segment contains *.lock files, treat it as still being written until we haven't seen
# any file in that segment change for this long. This prevents stale lock sentinels from
# blocking deletion forever after a crash.
LOCK_ACTIVITY_TIMEOUT_S = 10 * 60
# If wall time jumps by more than this between loops, avoid trusting mtime ages.
WALL_TIME_JUMP_S = 5 * 60


class LockActivityTracker:
  def __init__(self) -> None:
    # segment_path -> (newest_mtime, last_change_monotonic)
    self._last_seen: dict[str, tuple[float, float]] = {}

  def prune(self, active_paths: set[str]) -> None:
    for path in list(self._last_seen):
      if path not in active_paths:
        self._last_seen.pop(path, None)

  def observe(self, segment_path: str, newest_mtime: float, monotonic_now: float) -> float:
    prev = self._last_seen.get(segment_path)
    if prev is None or prev[0] != newest_mtime:
      self._last_seen[segment_path] = (newest_mtime, monotonic_now)
      return 0.0
    return monotonic_now - prev[1]


def get_lock_state(segment_path: str,
                   now: float | None = None,
                   monotonic_now: float | None = None,
                   activity_tracker: LockActivityTracker | None = None,
                   wall_time_reliable: bool = True) -> tuple[bool, bool]:
  """
  Returns (has_lock_files, has_active_locks).

  We consider a segment to have *active* locks if:
  - it contains at least one '*.lock' sentinel file, AND
  - any file in the segment has been modified within LOCK_ACTIVITY_TIMEOUT_S.
    If wall time jumps or files appear to be in the future, fall back to
    monotonic activity tracking to avoid permanent skips.
  """
  if now is None:
    # Wall time is required to compare against file mtimes.
    now = time.time()  # noqa: TID251

  has_lock = False
  newest_mtime: float | None = None

  try:
    for entry in os.scandir(segment_path):
      if entry.name.endswith(".lock"):
        has_lock = True
      try:
        mtime = entry.stat(follow_symlinks=False).st_mtime
      except OSError:
        continue
      newest_mtime = mtime if newest_mtime is None else max(newest_mtime, mtime)
  except (FileNotFoundError, NotADirectoryError):
    return False, False
  except OSError:
    # Be conservative if we can't inspect the directory.
    return True, True

  if not has_lock:
    return False, False

  # If we couldn't stat anything, err on the side of assuming it's active.
  if newest_mtime is None:
    return True, True

  idle_s = None
  if activity_tracker is not None:
    if monotonic_now is None:
      monotonic_now = time.monotonic()
    idle_s = activity_tracker.observe(segment_path, newest_mtime, monotonic_now)

  age_s = now - newest_mtime
  if wall_time_reliable and age_s >= 0:
    return True, age_s < LOCK_ACTIVITY_TIMEOUT_S

  if idle_s is None:
    return True, True
  return True, idle_s < LOCK_ACTIVITY_TIMEOUT_S


def has_preserve_xattr(d: str) -> bool:
  return getxattr(os.path.join(Paths.log_root(), d), PRESERVE_ATTR_NAME) == PRESERVE_ATTR_VALUE


def get_preserved_segments(dirs_by_creation: list[str]) -> set[str]:
  # skip deleting most recent N preserved segments (and their prior segment)
  preserved = set()
  for n, d in enumerate(filter(has_preserve_xattr, reversed(dirs_by_creation))):
    if n == PRESERVE_COUNT:
      break
    date_str, _, seg_str = d.rpartition("--")

    # ignore non-segment directories
    if not date_str:
      continue
    try:
      seg_num = int(seg_str)
    except ValueError:
      continue

    # preserve segment and two prior
    for _seg_num in range(max(0, seg_num - 2), seg_num + 1):
      preserved.add(f"{date_str}--{_seg_num}")

  return preserved


def deleter_thread(exit_event: threading.Event):
  lock_activity = LockActivityTracker()
  # Wall time is required to compare against file mtimes.
  last_wall_time = time.time()  # noqa: TID251
  while not exit_event.is_set():
    now = time.time()  # noqa: TID251
    monotonic_now = time.monotonic()
    wall_time_reliable = (now - last_wall_time) >= 0 and (now - last_wall_time) <= WALL_TIME_JUMP_S
    last_wall_time = now

    out_of_bytes = get_available_bytes(default=MIN_BYTES + 1) < MIN_BYTES
    out_of_percent = get_available_percent(default=MIN_PERCENT + 1) < MIN_PERCENT

    if out_of_percent or out_of_bytes:
      dirs = listdir_by_creation(Paths.log_root())
      lock_activity.prune({os.path.join(Paths.log_root(), d) for d in dirs})
      preserved_dirs = get_preserved_segments(dirs)

      # remove the earliest directory we can
      for delete_dir in sorted(dirs, key=lambda d: (d in DELETE_LAST, d in preserved_dirs)):
        delete_path = os.path.join(Paths.log_root(), delete_dir)

        has_lock, active_lock = get_lock_state(delete_path,
                                               now=now,
                                               monotonic_now=monotonic_now,
                                               activity_tracker=lock_activity,
                                               wall_time_reliable=wall_time_reliable)
        if active_lock:
          continue
        if has_lock:
          cloudlog.warning(f"stale lock files in {delete_path}, deleting anyway")

        if Path(Paths.log_root_external()).is_mount():
          out_of_bytes_external = get_available_bytes(default=MIN_BYTES + 1, path_type="external") < MIN_BYTES
          out_of_percent_external = get_available_percent(default=MIN_PERCENT + 1, path_type="external") < MIN_PERCENT

          if out_of_percent_external or out_of_bytes_external:
            dirs_external = listdir_by_creation(Paths.log_root_external())

            # remove the earliest external directory we can
            for delete_dir_external in sorted(dirs_external):
              delete_path_external = os.path.join(Paths.log_root_external(), delete_dir_external)
              try:
                cloudlog.warning(f"deleting {delete_path_external}")
                shutil.rmtree(delete_path_external)
                break
              except OSError:
                cloudlog.exception(f"issue deleting {delete_path_external}")

          # move directory from internal to external
          path_external = os.path.join(Paths.log_root_external(), delete_dir)
          try:
            cloudlog.warning(f"moving {delete_path} to {path_external}")
            start = time.monotonic()
            shutil.move(delete_path, path_external)
            cloudlog.warning(f"moved {delete_path} to {path_external} in {time.monotonic() - start:.2f}s")
            break
          except Exception:
            cloudlog.error(f"issue moving {delete_path} to {path_external}")
            try:
              cloudlog.warning(f"deleting {delete_path}")
              shutil.rmtree(delete_path)
              break
            except OSError:
              cloudlog.exception(f"issue deleting {delete_path}")
          continue

        try:
          cloudlog.info(f"deleting {delete_path}")
          shutil.rmtree(delete_path)
          break
        except OSError:
          cloudlog.exception(f"issue deleting {delete_path}")
      exit_event.wait(.1)
    else:
      exit_event.wait(30)


def main():
  deleter_thread(threading.Event())


if __name__ == "__main__":
  main()
