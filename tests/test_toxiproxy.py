"""The router that sends each proxy's toxics to the Toxiproxy that holds it."""

from chaos_score.toxiproxy import Toxiproxies


class Fake:
    def __init__(self):
        self.calls = []

    def add_toxic(self, proxy, name, kind, attributes):
        self.calls.append(("add", proxy))

    def remove_toxic(self, proxy, name):
        self.calls.append(("remove", proxy))

    def reset(self):
        self.calls.append(("reset",))

    def close(self):
        self.calls.append(("close",))


def test_external_proxies_get_their_own_calls_and_reset_reaches_every_toxiproxy():
    main, nasa = Fake(), Fake()
    router = Toxiproxies(main, {"nasa": nasa})

    router.add_toxic("nasa", "t", "timeout", {})
    router.remove_toxic("redis", "t")
    router.reset()
    router.close()

    assert nasa.calls == [("add", "nasa"), ("reset",), ("close",)]
    assert main.calls == [("remove", "redis"), ("reset",), ("close",)]
