"""Low-overhead RGB LED monitor for Ethernet and the configured primary service."""

from threading import Event, Thread
import time
from typing import Callable

from gpio_devices import LedChannels
from managed_services import PRIMARY_SERVICE_KEY, SERVICES_BY_KEY
from system_info import managed_service_state
from system_monitor import internet_reachable, network_state


PHASE_DURATION = 1.5
BLINK_INTERVAL = 0.25
PULSE_INTERVAL = 0.15


def primary_service_running() -> bool:
    """Read the primary service without taking the UI service-cache lock."""
    service = SERVICES_BY_KEY[PRIMARY_SERVICE_KEY]
    return managed_service_state(service, use_cache=False).runtime == "UP"


class StatusLedController:
    """Alternate network and application phases in one interruptible worker."""

    def __init__(
        self,
        on_failure: Callable[[Exception], None] | None = None,
        channels=None,
        network_probe=network_state,
        internet_probe=internet_reachable,
        service_probe=primary_service_running,
    ):
        self.channels = channels if channels is not None else LedChannels()
        self.network_probe = network_probe
        self.internet_probe = internet_probe
        self.service_probe = service_probe
        self.stop_event = Event()
        self.on_failure = on_failure
        self.error: Exception | None = None
        self.thread = Thread(target=self._run_guarded, name="status-led", daemon=True)

    def start(self):
        self.thread.start()

    def _wait(self, duration: float) -> bool:
        return self.stop_event.wait(duration)

    def _blink(self, led, duration: float):
        elapsed = 0.0
        while elapsed < duration and not self.stop_event.is_set():
            led.on()
            step = min(BLINK_INTERVAL, duration - elapsed)
            if self._wait(step):
                break
            elapsed += step
            if elapsed >= duration:
                break
            led.off()
            step = min(BLINK_INTERVAL, duration - elapsed)
            if self._wait(step):
                break
            elapsed += step
        led.off()

    def _double_red_pulse(self, led, duration: float):
        """Keep magenta dominant, briefly dropping blue for two red pulses."""
        elapsed = 0.0
        led.on()
        for _pulse in range(2):
            step = min(PULSE_INTERVAL, max(0.0, duration - elapsed))
            if step <= 0:
                break
            led.off()
            if self._wait(step):
                return
            elapsed += step
            led.on()
            step = min(PULSE_INTERVAL, max(0.0, duration - elapsed))
            if step <= 0:
                break
            if self._wait(step):
                led.off()
                return
            elapsed += step
        self._wait(max(0.0, duration - elapsed))

    def _network_phase(self):
        phase_started = time.monotonic()

        def remaining():
            return max(0.0, PHASE_DURATION - (time.monotonic() - phase_started))

        self.channels.all_off()
        state = self.network_probe()
        if not state.link_up:
            self._wait(remaining())
        elif state.ipv4:
            if self.internet_probe():
                self.channels.blue.on()
                self._wait(remaining())
            else:
                self._double_red_pulse(self.channels.blue, remaining())
        else:
            self._blink(self.channels.blue, remaining())

    def _application_phase(self):
        phase_started = time.monotonic()
        running = self.service_probe()
        self.channels.all_off()
        remaining = max(0.0, PHASE_DURATION - (time.monotonic() - phase_started))
        if running:
            self.channels.green.on()
            self._wait(remaining)
            self.channels.green.off()
        else:
            self._blink(self.channels.green, remaining)

    def _run_guarded(self):
        try:
            while not self.stop_event.is_set():
                self._network_phase()
                if not self.stop_event.is_set():
                    self._application_phase()
        except Exception as error:
            self.error = error
            if self.on_failure is not None:
                self.on_failure(error)
        finally:
            self.channels.all_off()

    def stop(self):
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2.0)
        self.channels.close()
