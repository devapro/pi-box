"""An event loop whose clock jumps to the next timer: five minutes of waiting take no time."""
import asyncio
import functools
import selectors


class _Selector(selectors.SelectSelector):
    loop = None

    def select(self, timeout=None):
        assert timeout is not None, "nothing is left to wait for"
        self.loop.now += max(timeout, 0)
        return super().select(0)


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        self.now = 0.0
        selector = _Selector()
        selector.loop = self
        super().__init__(selector)

    def time(self):
        return self.now


def scenario(function):
    """Run an async test in virtual time."""
    @functools.wraps(function)  # pytest looks for the fixtures in the signature
    def test(*args, **kwargs):
        with asyncio.Runner(loop_factory=VirtualLoop) as runner:
            runner.run(asyncio.wait_for(function(*args, **kwargs), 100_000_000))
    return test
