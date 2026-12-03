import threading

from watchdog import RiskWatchdog


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            return self.data.get(key)

    def set(self, key, value, nx=False, ex=None):
        with self.lock:
            if nx and key in self.data:
                return False
            self.data[key] = value
            return True

    def eval(self, script, numkeys, key, token):
        with self.lock:
            if self.data.get(key) == token:
                del self.data[key]
                return 1
            return 0

    def delete(self, key):
        with self.lock:
            self.data.pop(key, None)


class Notifier:
    def send(self, message):
        pass


def make_watchdog(callback):
    return RiskWatchdog(
        redis_client=FakeRedis(),
        exchanges={},
        notifier=Notifier(),
        unwind_callback=callback,
    )


def test_unwind_lock_prevents_concurrent_duplicate_close():
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def unwind(position):
        calls.append(position["base_asset"])
        entered.set()
        assert release.wait(timeout=2)
        return {"status": "UNWIND_PENDING", "verified_flat": False}

    watchdog = make_watchdog(unwind)
    # A second watchdog instance shares only Redis, as separate worker processes do.
    watchdog_peer = RiskWatchdog(
        redis_client=watchdog.redis,
        exchanges={},
        notifier=Notifier(),
        unwind_callback=unwind,
    )
    position = {"base_asset": "MEME", "qty": 15900}
    first_result = []
    thread = threading.Thread(
        target=lambda: first_result.append(
            watchdog._execute_unwind_and_finalize(position, "AUTO_EXIT")
        )
    )
    thread.start()
    assert entered.wait(timeout=2)

    second = watchdog_peer._execute_unwind_and_finalize(position, "DRIFT_SINGLE_LEG_REPAIR")
    assert second["status"] == "UNWIND_IN_PROGRESS"
    assert calls == ["MEME"]

    release.set()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert first_result[0]["status"] == "UNWIND_PENDING"
    assert calls == ["MEME"]


def test_single_leg_repair_uses_coordinated_unwind_path():
    callback_calls = []
    watchdog = make_watchdog(lambda position: callback_calls.append(position))
    coordinated = []

    def execute(position, trigger):
        coordinated.append((position, trigger))
        return {"status": "UNWIND_IN_PROGRESS"}

    watchdog._execute_unwind_and_finalize = execute
    position = {
        "base_asset": "MEME",
        "qty": 16900,
        "leg_a": {"qty": 16900},
        "leg_b": {"qty": 16900},
    }

    result = watchdog._repair_single_leg(position, 0.0, 15900.0)

    assert result is None
    assert callback_calls == []
    assert len(coordinated) == 1
    repaired_position, trigger = coordinated[0]
    assert repaired_position["qty"] == 15900.0
    assert trigger == "drift_single_leg_auto_repair"
