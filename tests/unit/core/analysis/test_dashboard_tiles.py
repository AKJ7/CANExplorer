import numpy as np
import pytest

from can_explorer.core.analysis.dashboard_tiles import (
    RateHistory,
    Tile,
    TileSet,
    id_tile_key,
    parse_id_tile_key,
    resample,
)


def test_tiles_are_unique_per_signal_or_identifier():
    tiles = TileSet()
    assert tiles.add(Tile('signal', 'EngineData.EngineSpeed', 'gauge'))
    assert not tiles.add(Tile('signal', 'EngineData.EngineSpeed', 'sparkline'))  # Changes the style
    assert tiles.add(Tile('id', id_tile_key(0x18FEF1FE, True)))
    assert [tile.style for tile in tiles.tiles] == ['sparkline', 'number']
    restored = TileSet.from_list(tiles.to_list() + [{'kind': 'bogus', 'key': 'x'}])
    assert restored.to_list() == tiles.to_list()
    tiles.remove('signal:EngineData.EngineSpeed')
    assert [tile.ident for tile in tiles.tiles] == ['id:18FEF1FE x']
    with pytest.raises(ValueError):
        Tile('signal', 'x', 'pie')


def test_identifier_keys():
    assert parse_id_tile_key(id_tile_key(0x7E8, False)) == (0x7E8, False)
    assert parse_id_tile_key('18FEF1FE x') == (0x18FEF1FE, True)
    with pytest.raises(ValueError):
        parse_id_tile_key('zz')


def test_resample_and_rates():
    assert resample(np.array([0.5, 2.5]), np.array([1.0, 2.0]), end=3.0, points=4) == [1.0, 1.0, 2.0]
    assert resample(np.array([]), np.array([]), end=1.0) == []
    rates = RateHistory()
    rates.sample(10.0, 100)
    assert rates.sample(11.0, 150) == 50 and rates.sample(13.0, 250) == 50
    assert list(rates.history) == [0.0, 50.0, 50.0]
