# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Minimal stdlib-only retry decorator for the exported screen recorder."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
import functools
import time
from typing import ParamSpec, TypeVar

_P = ParamSpec('_P')
_T = TypeVar('_T')


def _get_retry_iterator(
    retry_intervals: Sequence[float] | Callable[[], Iterable[float]],
) -> Iterator[float]:
  """Returns a fresh iterator over sleep intervals in seconds."""
  if callable(retry_intervals):
    return iter(retry_intervals())
  return iter(retry_intervals)


def retry_on_exception(
    *,
    retry_intervals: Sequence[float] | Callable[[], Iterable[float]],
    retry_value: type[Exception] | tuple[type[Exception], ...] | None,
) -> Callable[[Callable[_P, _T]], Callable[_P, _T]]:
  """Decorates a callable to retry on matching exceptions.

  Calls the wrapped function once and retries once per interval yielded by
  ``retry_intervals``, sleeping for each interval before the corresponding
  retry. When retries are exhausted or a non-matching exception is raised, the
  most recently raised exception is re-raised.

  Args:
    retry_intervals: Reusable sequence of sleep durations (in seconds) between
      attempts, or a zero-argument callable returning an iterable of durations.
      One-shot iterators are rejected.
    retry_value: Exception type or tuple of exception types to retry, matched
      with ``isinstance``. If ``None``, all ``Exception`` subclasses are
      retried.

  Returns:
    A decorator wrapping the target callable with retry logic.

  Raises:
    TypeError: If ``retry_intervals`` is a one-shot iterator.
  """
  if isinstance(retry_intervals, Iterator):
    raise TypeError(
        'retry_intervals must be a reusable Sequence or callable, not a'
        ' one-shot iterator.'
    )

  def decorator(func: Callable[_P, _T]) -> Callable[_P, _T]:
    @functools.wraps(func)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _T:
      interval_iterator = _get_retry_iterator(retry_intervals)
      while True:
        try:
          return func(*args, **kwargs)
        except Exception as e:  # pylint: disable=broad-exception-caught
          if retry_value is not None and not isinstance(e, retry_value):
            raise
          interval = next(interval_iterator, None)
          if interval is None:
            raise
          time.sleep(interval)

    return wrapper

  return decorator
