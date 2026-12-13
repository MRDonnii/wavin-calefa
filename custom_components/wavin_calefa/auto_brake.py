"""Optional learning of how hard the return limiter brakes.

What to try and how to judge it lives in brake_learning.py, and taking over
the setting safely in owned_register.py.
"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .auto_return import WavinCalefaAutoReturnManager
from .brake_learning import BrakeLearner, LearningSettings
from .const import REGISTER_RETURN_GAIN
from .modbus import WavinCalefaError
from .owned_register import OwnedRegisterManager, local_time

STATUS_TEXT: dict[str, tuple[str, str, str, str]] = {
    # code: (danish, english, danish description, english description)
    "off": (
        "Fra", "Off",
        "Bremsens styrke ændres ikke automatisk.",
        "The brake strength is not changed automatically.",
    ),
    "manual": (
        "Fra - ændret i hånden", "Off - changed by hand",
        "Bremsens styrke blev ændret uden om læringen, så den slog sig selv fra og lod din værdi stå.",
        "The brake strength was changed outside the learning, so it turned itself off and kept your value.",
    ),
    "mode": (
        "Returbegrænser er slået fra", "Return limiter is off",
        "Sæt Returmode til Maksimum, ellers er der ingen bremse at lære om.",
        "Set Return mode to Maximum, otherwise there is no brake to learn about.",
    ),
    "failsafe": (
        "Fejlsikring", "Failsafe",
        "Der mangler data fra anlægget. Din egen styrke bruges, til målingerne er tilbage.",
        "Readings from the unit are missing. Your own strength is used until they return.",
    ),
    "write_error": (
        "Kunne ikke ændre styrken", "Could not change the strength",
        "Anlægget tog ikke imod ændringen. Der prøves igen om lidt.",
        "The unit did not accept the change. It will be tried again shortly.",
    ),
    "learning": (
        "Starter", "Starting", "Gør klar til at måle.", "Getting ready to measure.",
    ),
    "settling": (
        "Falder til ro", "Settling",
        "Styrken er lige ændret. Der måles først, når huset har vænnet sig til den.",
        "The strength was just changed. Measuring starts when the house has settled.",
    ),
    "limit_moving": (
        "Venter på returgrænsen", "Waiting for the return limit",
        "Returgrænsen har flyttet sig meget, så målingen er startet forfra.",
        "The return limit moved a lot, so the measurement has started over.",
    ),
    "idle": (
        "Venter på varme", "Waiting for heating",
        "Der løber ikke varme til radiatorerne, så der er intet at måle.",
        "No heat flows to the radiators, so there is nothing to measure.",
    ),
    "baseline": (
        "Måler den nuværende styrke", "Measuring the present strength",
        "Måler, hvordan anlægget kører nu, så næste forsøg kan sammenlignes med det.",
        "Measuring how it runs now, so the next trial can be compared with it.",
    ),
    "trial": (
        "Prøver en ny styrke", "Trying a new strength",
        "En ny styrke prøves af. Den beholdes kun, hvis den er tydeligt bedre.",
        "A new strength is being tried. It is kept only if it is clearly better.",
    ),
    "not_needed": (
        "Bremsen er ikke i brug", "The brake is not in use",
        "Returvandet er næsten aldrig over grænsen, så styrken betyder ikke noget lige nu.",
        "The return is almost never above the limit, so the strength does not matter now.",
    ),
    "done": (
        "Har fundet den bedste", "Found the best",
        "Hverken svagere eller stærkere var bedre. Der prøves igen om tre uger.",
        "Neither weaker nor stronger was better. It will try again in three weeks.",
    ),
}

VERDICTS = {
    "measured": ("Målt", "Measured"),
    "better": ("Bedre, beholdt", "Better, kept"),
    "worse": ("Ikke bedre, gået tilbage", "Not better, went back"),
    "cooling": ("For lidt afkøling, gået tilbage", "Too little cooling, went back"),
    "unclear": ("Vejret eller grænsen ændrede sig, prøves igen",
                "The weather or the limit changed, will be tried again"),
}


class WavinCalefaBrakeLearningManager(OwnedRegisterManager):
    """Own the return limiter's gain while the learning is on."""

    register = REGISTER_RETURN_GAIN
    scale = 10
    value_key = "return_limiter_max_gain"
    store_suffix = "brake_learning"
    STATUS = STATUS_TEXT
    REASONS = {
        "trial": ("Prøver en ny styrke", "Trying a new strength"),
        "best": ("Bruger den bedste indtil nu", "Using the best so far"),
    }
    SETTINGS = {
        "weakest": (0.4, 0, 10),
        "strongest": (4.0, 0, 10),
        "step": (0.4, 0.1, 2),
        "days": (2, 1, 7),
        "priority": ("balanced", "calm", "cooling"),
    }

    def __init__(
        self, hass, entry, coordinator, auto_return: WavinCalefaAutoReturnManager
    ) -> None:
        """Initialize the manager."""
        super().__init__(hass, entry, coordinator)
        self._auto_return = auto_return
        self.learner = BrakeLearner()

    def _load_extra(self, saved: dict[str, Any]) -> None:
        self.learner = BrakeLearner.from_dict(saved.get("learner"))

    def _extra(self) -> dict[str, Any]:
        return {"learner": self.learner.as_dict()}

    def _started(self, value: float) -> None:
        self.learner.start(abs(value))

    def _changed_by_hand(self) -> None:
        # The user wants something else; do not go back to the old result,
        # but keep the log of earlier measurements for reference.
        results = list(self.learner.results)
        self.learner.reset()
        self.learner.results = results

    def _learning_settings(self) -> LearningSettings:
        return LearningSettings(**self.settings, target_cooling=self._auto_return.target)

    # -- user actions -----------------------------------------------------
    async def async_reset(self) -> None:
        """Forget what was learned and begin again from the user's own value."""
        async with self._lock:
            self.learner.reset()
            own = self.own_value
            if self.enabled and own is not None:
                self.learner.start(abs(own))
            await self._async_save()
        await self.async_evaluate()

    async def async_keep(self) -> None:
        """Make the best strength the user's own, and stop learning."""
        async with self._lock:
            best = self.learner.best
            if not self.enabled or best is None:
                raise HomeAssistantError("The learning is off, so there is nothing to keep")
            if self.current is None or abs(self.current + best) >= 0.05:
                try:
                    await self._async_write(-best, "best")
                except (WavinCalefaError, ValueError) as err:
                    raise HomeAssistantError(f"Could not set the strength: {err}") from err
            self._release("off")
            await self._async_save()
        self._notify()

    # -- public state -----------------------------------------------------
    def progress(self) -> float | None:
        """Return how far the running measurement is."""
        if not self.enabled:
            return None
        return self.learner.progress(time.time(), self._learning_settings())

    def latest_result(self, danish: bool) -> str:
        """Return the newest conclusion as short text."""
        if not self.learner.results:
            return "Ingen endnu" if danish else "None yet"
        result = self.learner.results[-1]
        strength = f"{result['strength']:.1f}"
        if danish:
            strength = strength.replace(".", ",")
        return f"{strength}: {VERDICTS[result['verdict']][0 if danish else 1]}"

    def describe_results(self, danish: bool) -> list[dict[str, Any]]:
        """Return all measurements, newest first."""
        return [
            {
                **{key: value for key, value in result.items() if key != "at"},
                "time": local_time(result["at"]),
                "verdict": VERDICTS[result["verdict"]][0 if danish else 1],
            }
            for result in reversed(self.learner.results)
        ]

    def attributes(self, danish: bool) -> dict[str, Any]:
        """Return the numbers behind the status."""
        progress = self.progress()
        return {
            "description": self.status_description(danish),
            **self.settings,
            "own_strength": None if self.own_value is None else abs(self.own_value),
            "current_strength": None if self.current is None else abs(self.current),
            "trying": self.learner.candidate if self.enabled else None,
            "best": self.learner.best,
            "progress": None if progress is None else round(progress),
        }

    # -- control ----------------------------------------------------------
    def _measure(self, now: float, data: dict[str, Any], valid: bool) -> None:
        limit = data.get("return_limiter_max_temperature")
        if not valid or not isinstance(limit, (int, float)):
            return
        meter = self._auto_return.calculator.meter
        in_place = (
            self.enabled
            and self.learner.wanted is not None
            and abs(self.current + self.learner.wanted) < 0.05
        )
        self.learner.observe(now, data, limit, meter[-1] if meter else None, in_place)

    async def _async_decide(self, now: float, data: dict[str, Any], value: float) -> None:
        learner = self.learner
        if learner.wanted is None:
            learner.start(abs(value))
        learner.decide(now, self._learning_settings())
        if abs(value + learner.wanted) >= 0.05:
            reason = "trial" if learner.candidate is not None else "best"
            if not await self._async_try_write(now, -learner.wanted, reason):
                return
            learner.applied(now)
            await self._async_save()
        if not learner.heating:
            self.status = "idle"
        elif learner.phase in ("baseline", "trial") and now < learner.settle_until:
            self.status = "settling"
        elif learner.phase in ("baseline", "trial") and learner.limit_moving(now):
            self.status = "limit_moving"
        else:
            self.status = learner.phase
