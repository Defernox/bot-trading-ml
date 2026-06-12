"""Tests single_instance.py — verrou mono-instance par socket."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import single_instance


class TestSingleInstance:
    def test_acquire_then_blocked(self):
        lock = single_instance.acquire("ml_bot")
        assert lock is not None
        try:
            assert single_instance.acquire("ml_bot") is None   # 2e instance bloquée
        finally:
            lock.close()

    def test_released_after_close(self):
        lock = single_instance.acquire("ml_bot")
        lock.close()
        lock2 = single_instance.acquire("ml_bot")
        assert lock2 is not None   # verrou repris après libération
        lock2.close()

    def test_is_running(self):
        assert single_instance.is_running("ml_bot") is False
        lock = single_instance.acquire("ml_bot")
        try:
            assert single_instance.is_running("ml_bot") is True
        finally:
            lock.close()

    def test_locks_are_independent(self):
        ml = single_instance.acquire("ml_bot")
        try:
            stack = single_instance.acquire("market_agent")   # autre nom → autre port
            assert stack is not None
            stack.close()
        finally:
            ml.close()
