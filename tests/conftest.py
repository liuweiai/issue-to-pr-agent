import os


def pytest_configure(config):
    # Project-local numbered workspaces avoid reusing a Windows temp directory owned by
    # another login. Respect an explicit runner location and pytest's normal retention.
    if os.name == "nt" and not config.option.basetemp and "PYTEST_DEBUG_TEMPROOT" not in os.environ:
        temp = config.rootpath / ".state" / "pytest"
        temp.mkdir(parents=True, exist_ok=True)
        os.environ["PYTEST_DEBUG_TEMPROOT"] = str(temp)


def pytest_addoption(parser):
    parser.addoption("--require-docker", action="store_true", help="fail when the sandbox image is unavailable")
