from __future__ import annotations

from dataclasses import dataclass
from os import getenv
from typing import Any, Callable

from app.browser.profile_identity import BrowserProfileIdentity


class UcProfileSessionError(RuntimeError):
    pass


@dataclass(slots=True)
class UcProfileSession:
    identity: BrowserProfileIdentity
    driver: Any
    _close_callback: Callable[[Any], None] | None = None
    _closed: bool = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._close_callback is not None:
            self._close_callback(self.driver)
        else:
            UcProfileSessionFactory.graceful_quit(self.driver)


class UcProfileSessionFactory:
    """Small construction boundary shared by production UC browser owners."""

    def __init__(self, uc_module: Any | None = None) -> None:
        self._uc_module = uc_module

    def build_options(
        self,
        identity: BrowserProfileIdentity,
        *,
        headless: bool,
        smoke_style: bool = False,
        running_as_root: bool = False,
    ) -> Any:
        uc_module = self._uc()
        options = uc_module.ChromeOptions()
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--no-first-run")
        options.add_argument("--no-default-browser-check")
        if running_as_root:
            options.add_argument("--no-sandbox")
        if not smoke_style:
            options.add_argument("--start-maximized")
            if headless:
                options.add_argument("--headless=new")
            try:
                options.page_load_strategy = "eager"
            except Exception:
                try:
                    options.set_capability("pageLoadStrategy", "eager")
                except Exception:
                    pass
        options.add_argument(f"--profile-directory={identity.profile_directory}")
        if identity.browser_binary is not None:
            options.binary_location = str(identity.browser_binary)
        return options

    def startup_kwargs(
        self,
        identity: BrowserProfileIdentity,
        *,
        options: Any,
        version_main: int | None,
        extra_kwargs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "options": options,
            "user_data_dir": str(identity.user_data_dir),
            "use_subprocess": True,
        }
        if version_main is not None:
            kwargs["version_main"] = version_main
        if extra_kwargs:
            if "user_data_dir" in extra_kwargs and str(extra_kwargs["user_data_dir"]) != str(identity.user_data_dir):
                raise UcProfileSessionError("uc_profile_identity_mismatch")
            kwargs.update(extra_kwargs)
        return kwargs

    def create_driver(
        self,
        identity: BrowserProfileIdentity,
        *,
        startup_kwargs: dict[str, Any],
    ) -> Any:
        expected_user_data_dir = str(identity.user_data_dir)
        if str(startup_kwargs.get("user_data_dir") or "") != expected_user_data_dir:
            raise UcProfileSessionError("uc_profile_identity_mismatch")
        options = startup_kwargs.get("options")
        arguments = tuple(
            str(argument)
            for argument in (
                getattr(options, "arguments", None)
                or getattr(options, "_arguments", None)
                or ()
            )
        )
        expected_profile_argument = f"--profile-directory={identity.profile_directory}"
        profile_arguments = tuple(
            argument for argument in arguments if argument.startswith("--profile-directory=")
        )
        if not profile_arguments or any(
            argument != expected_profile_argument for argument in profile_arguments
        ):
            raise UcProfileSessionError("uc_profile_directory_mismatch")
        return self._uc().Chrome(**startup_kwargs)

    def open(
        self,
        identity: BrowserProfileIdentity,
        *,
        headless: bool,
        version_main: int | None = None,
    ) -> UcProfileSession:
        options = self.build_options(identity, headless=headless)
        kwargs = self.startup_kwargs(
            identity,
            options=options,
            version_main=version_main,
        )
        return UcProfileSession(
            identity=identity,
            driver=self.create_driver(identity, startup_kwargs=kwargs),
        )

    @staticmethod
    def graceful_quit(driver: Any | None) -> None:
        if driver is None:
            return
        driver.quit()

    def _uc(self) -> Any:
        if self._uc_module is not None:
            return self._uc_module
        try:
            import undetected_chromedriver as uc_module
        except ImportError as exc:  # pragma: no cover - environment-specific guard
            raise UcProfileSessionError("undetected_chromedriver_unavailable") from exc
        self._uc_module = uc_module
        return uc_module


class ProductionUcProfileSessionFactory:
    """Adapter over the mature production startup/cleanup implementation."""

    def __init__(
        self,
        *,
        startup_context: str = "production_auth_verification",
    ) -> None:
        self._startup_context = str(startup_context or "production_auth_verification")

    def open(
        self,
        identity: BrowserProfileIdentity,
        *,
        headless: bool,
        version_main: int | None = None,
    ) -> UcProfileSession:
        from app.browser import hello_1688

        del version_main  # The mature startup path reads the same configured value.
        startup = hello_1688._start_uc_driver_with_startup_retry(
            str(identity.user_data_dir),
            headless=headless,
            visible_debug=False,
            startup_context=self._startup_context,
            profile_identity=identity,
        )
        if startup.driver is None:
            reason = startup.failure.reason if startup.failure is not None else "browser_start_failed"
            raise UcProfileSessionError(str(reason or "browser_start_failed"))

        def close_driver(driver: Any) -> None:
            hello_1688._cleanup_1688_browser_lifecycle(
                driver,
                identity.user_data_dir,
                cleanup_context=self._startup_context,
                visible_debug=False,
                profile_directory=identity.profile_directory,
            )

        return UcProfileSession(
            identity=identity,
            driver=startup.driver,
            _close_callback=close_driver,
        )


def configured_uc_version_main() -> int | None:
    raw_value = getenv("UC_CHROME_VERSION_MAIN", "").strip()
    if not raw_value:
        return None
    try:
        return int(raw_value)
    except ValueError:
        return None
