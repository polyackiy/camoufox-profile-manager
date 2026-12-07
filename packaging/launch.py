"""PyInstaller entry point: double-click opens the native desktop window."""
if __name__ == "__main__":
    # PyInstaller's override routes worker/resource-tracker invocations away
    # from desktop startup. Dependencies can spawn these helpers on macOS too.
    from multiprocessing import freeze_support

    freeze_support()

    import sys

    if sys.argv[1:] == ["--sync-recovery-verify"]:
        from camoufox_pm.sync.recovery import recovery_worker_main

        raise SystemExit(recovery_worker_main())

    # The SDK re-enters sys.executable with this exact module and exchanges
    # JSON over pipes. A frozen executable otherwise opens another desktop.
    if sys.argv[1:] == ["-m", "camoucore.camoufox.host_rendering"]:
        import runpy

        runpy.run_module("camoucore.camoufox.host_rendering", run_name="__main__")
        raise SystemExit(0)

    from camoufox_pm.desktop import finish_packaged_desktop, main

    main()
    finish_packaged_desktop()
