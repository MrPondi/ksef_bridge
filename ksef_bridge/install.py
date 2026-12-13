from ksef_bridge.custom_fields import make_custom_fields


def after_install() -> None:
	make_custom_fields()


def after_migrate() -> None:
	make_custom_fields()
