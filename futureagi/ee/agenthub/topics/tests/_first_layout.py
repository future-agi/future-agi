"""Observe the numeric pools on the first layout in a fresh interpreter."""

import sys

import numpy as np
from threadpoolctl import threadpool_info


def check_first_layout():
    assert "sklearn" not in sys.modules
    from ee.agenthub.topics import map_layout

    assert any(
        pool["user_api"] == "blas" and pool["num_threads"] > 1
        for pool in threadpool_info()
    )
    seen = {}

    def observe(frame, event, arg):
        if event == "return":
            if frame.f_code is map_layout._reduce.__code__:
                seen["pca"] = threadpool_info()
            elif frame.f_code.co_qualname == "TSNE.fit_transform":
                seen["tsne"] = threadpool_info()

    points = np.random.default_rng(1).normal(size=(32, 6))
    sys.setprofile(observe)
    try:
        coords = map_layout.layout(points)
    finally:
        sys.setprofile(None)
    assert coords.shape == (32, 3)
    assert seen.keys() == {"pca", "tsne"}
    for pools in seen.values():
        assert any(pool["user_api"] == "openmp" for pool in pools)
        assert all(pool["num_threads"] == 1 for pool in pools)


if __name__ == "__main__":
    check_first_layout()
