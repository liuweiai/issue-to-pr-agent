def pytest_addoption(parser):
    parser.addoption("--require-docker", action="store_true", help="fail when the sandbox image is unavailable")
