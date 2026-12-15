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

"""Minimal stdlib-only address-family support checks for the screen recorder."""

from __future__ import annotations

import functools
import socket


@functools.cache
def _address_family_supported(family: int) -> bool:
  """Returns whether creating a TCP socket for ``family`` succeeds."""
  try:
    with socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP):
      return True
  except OSError:
    return False


def ipv4_address_family_supported() -> bool:
  """Returns whether AF_INET TCP sockets are supported on this host."""
  return _address_family_supported(socket.AF_INET)


def ipv6_address_family_supported() -> bool:
  """Returns whether AF_INET6 TCP sockets are supported on this host."""
  family = getattr(socket, 'AF_INET6', None)
  if family is None:
    return False
  return _address_family_supported(family)
