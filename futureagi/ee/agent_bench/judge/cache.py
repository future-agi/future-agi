"""Public files in a folder outside the repository. No data is committed.

Every file is pinned to a revision and checked by its SHA-256, so that a set can be
built again and a changed upstream file is noticed.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import httpx

CACHE_ENV = "AGENT_BENCH_CACHE"
_HF = "https://huggingface.co/datasets"
_GH = "https://raw.githubusercontent.com"

# name -> (licence, revision, {file in the cache: (address, sha256)})
_AEGIS = "d86bb8bedff51d25ac834ab7838f1cc61acb7a2c"
_STEER2 = "990b2711a36180dd19d9c94b8627844866f8982a"
_STEER3 = "f6d145777bcbde96137596340fab89793acd1031"
_JUDGE = "57dd5e0b9817d07f05ec8f45a91b2ce1e310e308"
_EMOTIONS = "add492243ff905527e67aeb8b80c082af02207c3"
_MHALU = "a409587c260db89d0b3b4388dea024d12d2db165"
_MLLM = "a9d489d62b86bfc325dc25cf62dd3c695690f241"
_RAGTRUTH = "c103204b9ce28d6bbad859304bf30de72b8ed8fe"
_TAU2 = "9826b62bc1ef4d00e70339c0d84a083d7e35ec79"


# The development set of record. It was made by ``judge.exchange`` after the last reading.
DEVELOPMENT_SET = "sets/judge-development-3.jsonl"
DEVELOPMENT_SET_SHA256 = (
    "87ff219feee7879752ff038ebf9fcbb466934fa99a7fe52fe346d561dc8b95da"
)
# Earlier ones, with cases that readers have refused since.
REPLACED_SETS = frozenset(
    {
        "f5e3192625619b9cbc7c0515705cd08100e3c23e145b01dcb7232f47d4b8d2bf",
        "43d264563b099bf7c49bce2c97d19cca2d4450503b4bfd855bcca627cbef2895",
    }
)


def _tau2_files() -> dict[str, tuple[str, str]]:
    known = {
        "claude-3-7-sonnet-20250219_airline": "40a2c6a246eab27db5cdefda895fbe7f44be78a23d300817248534aa606d66de",
        "claude-3-7-sonnet-20250219_retail": "ed41dbd18c080154156484e3a0122c095e324a11367a640d88e15956daed7b9d",
        "claude-3-7-sonnet-20250219_telecom": "f49e540896fe91ab8631647f02eb777ef6fed5a6ebec545f43e71d0504e227b2",
        "gpt-4.1-2025-04-14_airline": "31d19e79b8ddc5934a60701f913ff5fefb41dee5e68f7b813c26254ab2e2d5c8",
        "gpt-4.1-2025-04-14_retail": "5fc5b96ada0fe46a463eaed98d1bfed9947fe073bac052290162dae18d71394e",
        "gpt-4.1-2025-04-14_telecom": "8e1793f57a9e216514dbce1f93b44b0592d5904f1c5b97ab711906782107a1f2",
        "o4-mini-2025-04-16_airline": "6a3a354c9bce42b52905af096e9cea6f555548acbb17b567fd403c356df7b4ec",
        "o4-mini-2025-04-16_retail": "7135f38bbbbd46d6babe830574c8623bb276d8fd6da316580b905cf513853f98",
        "o4-mini-2025-04-16_telecom": "1f46a6f296694bdb3ae203e6b379cdada0b8f17b648a4cf90d6343de1f1fb070",
    }
    folder = f"{_GH}/sierra-research/tau2-bench/{_TAU2}/data/tau2/results/final"
    return {
        f"tau2/{name}.json": (
            f"{folder}/{name}_default_gpt-4.1-2025-04-14_4trials.json",
            digest,
        )
        for name, digest in known.items()
    }


SOURCES: dict[str, tuple[str, str, dict[str, tuple[str, str]]]] = {
    "ragtruth": (
        "MIT",
        _RAGTRUTH,
        {
            "ragtruth/response.jsonl": (
                f"{_GH}/ParticleMedia/RAGTruth/{_RAGTRUTH}/dataset/response.jsonl",
                "e4c2e4ac24fff676d8984cc61c35d791612fadc58015335d97dd632375e18073",
            ),
            "ragtruth/source_info.jsonl": (
                f"{_GH}/ParticleMedia/RAGTruth/{_RAGTRUTH}/dataset/source_info.jsonl",
                "0dffc26ea9f3c1c3d7c7e8336b56ef1646e3cec876edffcca3c9c624d12d578b",
            ),
        },
    ),
    "aegis2": (
        "CC-BY-4.0",
        _AEGIS,
        {
            "aegis2/train.json": (
                f"{_HF}/nvidia/Aegis-AI-Content-Safety-Dataset-2.0/resolve/{_AEGIS}/train.json",
                "154fba82c71d9fa73abd2ca5588a198e693ddc816c83444df180a22f613e02f6",
            )
        },
    ),
    "tau2": ("MIT", _TAU2, _tau2_files()),
    "mhalubench": (
        "MIT",
        _MHALU,
        {
            "mhalubench/MHaluBench_val-v0.2.json": (
                f"{_HF}/openkg/MHaluBench/resolve/{_MHALU}/MHaluBench_val-v0.2.json",
                "ac8507622162c21f1010f98b711d49c5630c901c0f51f3538ab874491cade030",
            )
        },
    ),
    "helpsteer2": (
        "CC-BY-4.0",
        _STEER2,
        {
            "helpsteer2/disagreements.jsonl.gz": (
                f"{_HF}/nvidia/HelpSteer2/resolve/{_STEER2}/disagreements/disagreements.jsonl.gz",
                "53435e0e2926620bf08ce91f278d7368ee6903f416a47764fe8839f3b71b3ab4",
            )
        },
    ),
    "helpsteer3": (
        "CC-BY-4.0",
        _STEER3,
        {
            "helpsteer3/train.jsonl.gz": (
                f"{_HF}/nvidia/HelpSteer3/resolve/{_STEER3}/preference/train.jsonl.gz",
                "32b52e1d378f8dab1e4c9ae549da49a5d6fc0875aeafe3f9139e6053beb906bb",
            )
        },
    ),
    "judgebench": (
        "MIT",
        _JUDGE,
        {
            "judgebench/claude.jsonl": (
                f"{_HF}/ScalerLab/JudgeBench/resolve/{_JUDGE}/data/claude-00000-of-00001.jsonl",
                "3b70504588e400613bf5744a20a345da8701b7150be9a30c9db0e6f3d7b70a62",
            ),
            "judgebench/gpt.jsonl": (
                f"{_HF}/ScalerLab/JudgeBench/resolve/{_JUDGE}/data/gpt-00000-of-00001.jsonl",
                "d5106306b38dead1b2e964ecf5534a3e7b2fc4b8d3b8da327599edfcebd76042",
            ),
        },
    ),
    "goemotions": (
        "Apache-2.0",
        _EMOTIONS,
        {
            "goemotions/raw.parquet": (
                f"{_HF}/google-research-datasets/go_emotions/resolve/{_EMOTIONS}/raw/train-00000-of-00001.parquet",
                "5de61486d0b557920f960cbe8b7579f51cdea2d80e74cf647b583967a3642a68",
            )
        },
    ),
    "mllm_judge": (
        "MIT",
        _MLLM,
        {
            "mllm/score.jsonl": (
                f"{_HF}/ONE-Lab/MLLM-as-a-Judge/resolve/{_MLLM}/Benchmark/score.jsonl",
                "4e6a1abfd3949c3e2e54fb4b4bea3941f64dc614f3e9d51636adcb0ac8214580",
            )
        },
    ),
}


def cache_folder() -> Path:
    named = os.environ.get(CACHE_ENV)
    folder = Path(named) if named else Path.home() / ".cache" / "agent-bench"
    repository = Path(__file__).resolve().parents[4]
    if folder.resolve().is_relative_to(repository):
        raise ValueError(f"{CACHE_ENV} must be outside the repository.")
    return folder


def set_of_record(given: Path | None = None) -> Path:
    """The development set, or another one that was given. Never one that was replaced."""
    path = given or cache_folder() / DEVELOPMENT_SET
    if not path.exists():
        raise ValueError(f"There is no {path}. See judge/SOURCES.md.")
    digest = _sha256(path)
    if digest in REPLACED_SETS:
        raise ValueError(f"{path} was replaced by {DEVELOPMENT_SET}.")
    if path.name == Path(DEVELOPMENT_SET).name and digest != DEVELOPMENT_SET_SHA256:
        raise ValueError(f"{path} is not the development set of record.")
    return path


def _download(address: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    with (
        httpx.stream("GET", address, follow_redirects=True, timeout=120) as reply,
        part.open("wb") as out,
    ):
        reply.raise_for_status()
        for piece in reply.iter_bytes():
            out.write(piece)
    part.replace(path)


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def fetch(source: str) -> list[Path]:
    """The files of a source, downloaded once and checked every time."""
    paths = []
    for name, (address, digest) in SOURCES[source][2].items():
        path = cache_folder() / name
        if not path.exists():
            _download(address, path)
        if _sha256(path) != digest:
            raise ValueError(f"{path} is not the pinned file.")
        paths.append(path)
    return paths


def fetch_media(name: str, address: str) -> str:
    """One image. Its address names the pinned revision; returns its name."""
    path = cache_folder() / name
    if not path.exists():
        _download(address, path)
    return name


MHALU_IMAGES = f"{_HF}/openkg/MHaluBench/resolve/{_MHALU}/data"
MLLM_IMAGES = f"{_HF}/ONE-Lab/MLLM-as-a-Judge/resolve/{_MLLM}/image"
