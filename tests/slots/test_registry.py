from pathlib import Path
from tempfile import TemporaryDirectory
from slots.models import Registry
from slots.registry import RegistryStore

def test_registry_store_round_trip():
    with TemporaryDirectory() as directory:
        store = RegistryStore(Path(directory)); store.save(Registry())
        assert store.load().to_dict()["version"] == 1
