"""Fail closed until Task 14 supplies a durable AI queue consumer."""


def main():
    raise SystemExit(
        "ai-worker is disabled: durable AI queue wiring is required"
    )


if __name__ == "__main__":
    main()
