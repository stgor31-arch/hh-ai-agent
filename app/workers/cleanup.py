"""Best-effort owned-resource cleanup with deterministic error preservation."""


async def cleanup_owned(*steps):
    """Run every async cleanup step once and re-raise the first failure."""

    primary_error = None
    for step in steps:
        try:
            await step()
        except BaseException as exc:
            if primary_error is None:
                primary_error = exc
    if primary_error is not None:
        raise primary_error
