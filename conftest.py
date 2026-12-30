"""Record ordinary pytest runs from this checkout, including explicit paths."""


def pytest_addoption(parser):
    parser.addoption("--release-timing", action="store_true", help="Label the ordinary release suite")


def pytest_configure(config):
    # The standalone timing command supplies the same plugin via -p, even
    # when exercising a tiny test project without this conftest.
    if not config.pluginmanager.hasplugin("pytest_timings"):
        from ops import pytest_timings
        pytest_timings.pytest_configure(config)
