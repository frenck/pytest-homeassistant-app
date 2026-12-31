"""Print the guide and reference of this version: `python -m pytest_homeassistant_app`."""

from importlib.resources import files

from .reference import make_reference


def main() -> None:
    """Print the guide, with the reference after it."""
    guide = files("pytest_homeassistant_app") / "guide.md"
    text = guide.read_text(encoding="utf-8")
    print(text, make_reference(), sep="\n", end="")  # noqa: T201


if __name__ == "__main__":
    main()
