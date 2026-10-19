"""rpg-kit must be the vendored wheel pinned by sha256, never a package resolved from an index."""
import base64
import hashlib
import importlib.metadata
import pathlib
import zipfile

import rpg_kit

WHEEL = pathlib.Path(__file__).resolve().parents[1] / "vendor" / "rpg_kit-0.1.1-py3-none-any.whl"
SHA256 = "1cba45d139ae7a4abb571dd66b20755260de1303f5260f0f0e3c799684e835b1"


def test_rpg_kit_is_the_vendored_wheel():
    assert sorted(WHEEL.parent.glob("rpg_kit-*.whl")) == [WHEEL]
    assert hashlib.sha256(WHEEL.read_bytes()).hexdigest() == SHA256
    assert rpg_kit.__version__ == "0.1.1"
    dist = importlib.metadata.distribution("rpg-kit")
    assert dist.version == "0.1.1"
    with zipfile.ZipFile(WHEEL) as wheel:
        expected = {n for n in wheel.namelist() if not n.startswith("rpg_kit-0.1.1.dist-info/")}
        installed = {}
        for entry in dist.files:
            name = entry.as_posix()
            if name.startswith(("rpg_kit-0.1.1.dist-info/", "../../bin/")) or name.endswith(".pyc"):
                assert not name.endswith(".pth"), name
                continue
            installed[name] = entry
        assert set(installed) == expected  # nothing more (no .pth, no other package), nothing less
        for name, entry in installed.items():
            content = entry.locate().read_bytes()
            assert content == wheel.read(name), name
            digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
            assert entry.hash is not None and entry.hash.value == digest, name
    assert not any(str(f).endswith(".pth") for f in dist.files)


def test_rpg_kit_is_not_a_resolvable_dependency():
    # The name is free on PyPI: declaring it would let pip install another package.
    requires = importlib.metadata.distribution("rpg-gm-agents").requires or []
    assert not any(req.lower().replace("_", "-").startswith("rpg-kit") for req in requires)


def unowned_pth_files(site_dir):
    # A .pth runs code at every start; the RECORD check above cannot see one dropped outside any RECORD.
    owned = {f.as_posix() for d in importlib.metadata.distributions(path=[str(site_dir)]) for f in d.files or []}
    return sorted(p.name for p in site_dir.glob("*.pth") if p.name not in owned and p.name != "_virtualenv.pth")


def test_no_unowned_pth_in_site_packages():
    assert unowned_pth_files(pathlib.Path(rpg_kit.__file__).resolve().parent.parent) == []
