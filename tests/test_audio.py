import numpy as np

from bridge.audio import FRAME_BYTES, FRAME_SAMPLES, MAX_BUFFER, SILENCE, Mixer


def pcm(value, frames=1):
    return np.full(FRAME_SAMPLES * frames, value, dtype="<i2").tobytes()


def test_silence_until_prebuffered():
    m = Mixer()
    m.push("a", pcm(100, 2))
    assert m.pull() == SILENCE
    m.push("a", pcm(100))
    assert m.pull() == pcm(100)


def test_mix_and_clip():
    m = Mixer()
    m.push("a", pcm(1000, 3))
    m.push("b", pcm(-300, 3))
    assert m.pull() == pcm(700)
    m.clear()
    m.push("a", pcm(30000, 3))
    m.push("b", pcm(30000, 3))
    assert m.pull() == pcm(32767)


def test_buffer_is_bounded():
    m = Mixer()
    m.push("a", pcm(1, 100))
    assert len(m._buffers["a"]) <= MAX_BUFFER
    m.remove("a")
    assert m.pull() == SILENCE and len(SILENCE) == FRAME_BYTES
