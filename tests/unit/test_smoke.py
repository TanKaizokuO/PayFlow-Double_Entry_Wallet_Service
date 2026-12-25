import payflow.core.config


def test_package_imports_and_settings_load() -> None:
    assert payflow.core.config.get_settings().env == "test"
