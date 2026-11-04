import pytest
from travelops.profile import load_profile, data_dir


def test_defaults_and_yaml_values(tmp_path):
    p = load_profile(tmp_path)
    assert p.home_airports == () and p.nearby_airports == () and p.currency == "EUR" and p.travellers.adults == 1
    (tmp_path / "profile.yml").write_text(
        "home_airports: [LIS]\ncurrency: USD\ntravellers: {adults: 2}\ncabin: business\nstays: {adults: 3, min_rating: 9}\n"
    )
    p = load_profile(tmp_path)
    assert p.home_airports == ("LIS",) and p.currency == "USD" and p.cabin == "business"
    assert p.travellers.adults == 2 and p.stays.adults == 3 and p.stays.min_rating == 9


def test_invalid_baggage_and_numbers_are_clear(tmp_path):
    (tmp_path / "profile.yml").write_text("baggage: mystery\n")
    with pytest.raises(ValueError, match="baggage"):
        load_profile(tmp_path)
    (tmp_path / "profile.yml").write_text("travellers: {adults: 0}\n")
    with pytest.raises(ValueError, match="adults"):
        load_profile(tmp_path)


def test_data_directory_override(tmp_path, monkeypatch):
    assert data_dir(tmp_path) == tmp_path / "data"
    monkeypatch.setenv("TRAVELOPS_DATA", str(tmp_path / "custom"))
    assert data_dir(tmp_path) == tmp_path / "custom"


def test_no_origin_means_the_home_airports(tmp_path):
    from travelops.kinds import flight_query

    with pytest.raises(ValueError, match="origin"):
        flight_query(load_profile(tmp_path), None, "SPU", "2026-10-22")
    (tmp_path / "profile.yml").write_text("home_airports: [LJU]\n")
    assert flight_query(load_profile(tmp_path), None, "SPU", "2026-10-22").origins == ("LJU",)
    assert flight_query(load_profile(tmp_path), "VIE", "SPU", "2026-10-22").origins == ("VIE",), "a named one wins"


def test_home_is_fixed_whatever_the_current_directory(tmp_path, monkeypatch):
    from travelops import profile

    checkout, user, elsewhere = tmp_path / "checkout", tmp_path / "user", tmp_path / "elsewhere"
    for folder in (checkout, user, elsewhere):
        folder.mkdir()
    monkeypatch.setattr(profile, "PACKAGE_ROOT", checkout)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.delenv("TRAVELOPS_HOME", raising=False)
    monkeypatch.chdir(elsewhere)
    (elsewhere / "profile.yml").write_text("currency: USD\n")
    assert profile.home() == user / ".travelops", "an installed package, not a source checkout"
    (checkout / "pyproject.toml").write_text("")
    (checkout / "src" / "travelops").mkdir(parents=True)
    assert profile.home() == checkout, "the checkout the package runs from, not the current directory"
    (checkout / "profile.yml").write_text("currency: EUR\n")
    assert profile.home() == checkout, "creating a profile does not move the home"
    assert profile.stray_profile(checkout) == elsewhere / "profile.yml", "the one here is not read, and is said so"
    monkeypatch.setenv("TRAVELOPS_HOME", str(tmp_path / "set"))
    assert profile.home() == tmp_path / "set"
    assert profile.profile_path(profile.home()) == tmp_path / "set" / "profile.yml"
