import pytest

from offline import offline


@pytest.fixture
def env():
    with offline() as sandbox:
        yield sandbox


@pytest.fixture
def store(env):
    env.acc.set_registered("orbit-a")
    return env.acc.store("orbit-a")
