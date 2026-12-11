import asyncio
import sys

import qasync

from can_explorer import settings
from can_explorer.main_application import MainApplication
from can_explorer.sys.crash_log import CrashLog, crash_log_dir
from can_explorer.sys.system_report import application_header
from can_explorer.sys.environment import sanitize_snap_environment
from can_explorer.sys.log_handler import get_logger, setup_logging

logger = get_logger(__name__)


def start_crash_log() -> CrashLog:
    """Write a crash report if the application crashes (see `can_explorer/sys/crash_log.py`)."""
    crash_log = CrashLog(crash_log_dir())
    if previous := crash_log.start(application_header()):
        logger.warning(f'The previous run crashed, its crash report is {previous}: please attach it to a bug report')
    if crash_log.enabled:
        logger.debug(f'Crash report enabled: {crash_log.path}')
    return crash_log


# Plugins (core/app/plugins.py): --no-plugins starts without any, --plugins-only=a,b with only those
NO_PLUGINS_OPTION = '--no-plugins'
PLUGINS_ONLY_OPTION = '--plugins-only'


def take_plugin_options(argv: list) -> dict:
    """Remove the plugin options from `argv` (in place: the settings parser does not know them) and return them as
    keyword arguments of plugins.start."""
    from can_explorer.core.app import plugins

    options = {'none': False, 'only': None}
    kept = [argv[0]] if argv else []
    arguments = iter(argv[1:])
    for argument in arguments:
        if argument == NO_PLUGINS_OPTION:
            options['none'] = True
        elif argument.startswith(PLUGINS_ONLY_OPTION + '='):
            options['only'] = plugins.parse_only(argument.split('=', 1)[1])
        elif argument == PLUGINS_ONLY_OPTION:
            options['only'] = plugins.parse_only(next(arguments, ''))
        else:
            kept.append(argument)
    argv[:] = kept
    return options


def start_plugins(options: dict) -> None:
    """Load the plugins before the window (and so the protocol list and the security add-ons) is built."""
    from can_explorer.core.app import plugins

    manager = plugins.start(signers=plugins.default_signers, **options)
    loaded = sum(1 for record in manager.records.values() if record.state == plugins.LOADED)
    logger.info(f'Plugins: {len(manager.records)} found, {loaded} loaded')


def run_app() -> int:
    plugin_options = take_plugin_options(sys.argv)
    settings.apply_cli_args()
    setup_logging()
    logger.info('Starting application')
    if restored := sanitize_snap_environment():
        logger.info(f'Removed snap runtime from environment: {", ".join(restored)}')
    crash_log = start_crash_log()  # After the environment is final, so the report shows the one Qt uses
    start_plugins(plugin_options)
    try:
        return _run()
    finally:
        crash_log.stop()


def _run() -> int:
    app = MainApplication()
    # Qt and asyncio share a single event loop, so coroutines and Qt signals run on the GUI thread
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    app_closed = asyncio.Event()
    app.aboutToQuit.connect(app_closed.set)
    with loop:
        loop.run_until_complete(app_closed.wait())
    logger.info('Exiting app. Have a nice day!')
    return 0


DESKTOP_ENTRY_OPTIONS = ('--install-desktop-entry', '--uninstall-desktop-entry')
# Loads every interface the installation should have and exits (see can_explorer/core/interfaces/interface_check.py)
CHECK_INTERFACES_OPTION = '--check-interfaces'


def main():
    if len(sys.argv) == 2 and sys.argv[1] in DESKTOP_ENTRY_OPTIONS:
        from can_explorer import desktop

        sys.exit(desktop.run(sys.argv[1]))
    if len(sys.argv) == 2 and sys.argv[1] == CHECK_INTERFACES_OPTION:
        from can_explorer.core.interfaces import interface_check

        sys.exit(interface_check.run())
    sys.exit(run_app())


if __name__ == '__main__':
    main()
