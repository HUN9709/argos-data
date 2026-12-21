"""5.7.8 normalized KRX rows, delta books and typed Parquet. Synthetic tape only."""
from copy import deepcopy
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

if __package__:
    from . import depth_codec as tape
else:
    import depth_codec as tape


START = 1797811200000
SYMBOL = "005930"


def tick(t, qty=1, price=70000):
    return dict(symbol=SYMBOL, kind="tick", ts=START+t, exchange_ts=START+t,
                volume=qty, price=price, cumulative=qty, side=1)


def book(t, bids=10, asks=10):
    return dict(symbol=SYMBOL, kind="book", ts=START+t, exchange_ts=START+t,
                bids=[[70000-i*100, 1+i] for i in range(bids)],
                asks=[[70100+i*100, 101+i] for i in range(asks)])


def fixture():
    changed = book(12)
    changed["asks"][2][1] += 1
    return [book(0), tick(0), book(5), changed, book(13,2,4), book(14,1,5),
            tick(14), book(15), tick(29999), book(29999), book(30000), tick(31000)]


class DeltaBooks(TestCase):
    def test_snapshot_interval_and_sparse_changes(self):
        rows = fixture()
        parts = tape.columns(rows)
        records = parts["book"]
        self.assertEqual([r[3] for r in records],[1,0,0,0,0,0,0,1])
        self.assertEqual([len(records[i][-1]) for i in (0,1,2,7)],[60,0,3,60])
        self.assertEqual(records[2][-1],[12,70300,104])
        self.assertEqual(tape.restore(parts,SYMBOL),rows)

    def test_expansion_contraction_and_same_timestamp_preserve_order(self):
        rows = [tick(1), book(1), tick(1), book(1,2,1), book(1,1,3), book(2,5,4), tick(2)]
        parts = tape.columns(rows)
        self.assertEqual([r[0] for r in parts["book"]],[1,3,4,5])
        self.assertEqual(tape.restore(parts,SYMBOL),rows)
        regenerated = tape.columns(tape.restore(parts,SYMBOL))
        self.assertEqual(regenerated,parts)

    def test_reject_duplicate_missing_and_reversed_sequences(self):
        base = tape.columns(fixture())
        for offset in (0,1,50,False):
            parts = deepcopy(base)
            parts["tick"][1] = (offset,*parts["tick"][1][1:])
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                tape.restore(parts,SYMBOL)
        for key in ("tick","book"):
            parts = deepcopy(base)
            parts[key].reverse()
            with self.assertRaises(ValueError):
                tape.restore(parts,SYMBOL)

    def test_reject_invalid_snapshot_or_delta(self):
        for index,settings in ((0,{3:0}),(0,{3:3}),(0,{3:True}),(0,{4:0}),
                               (0,{6:[0,70000,5]}),(-1,{3:0}),(1,{6:[22,70100,1]}),
                               (1,{6:[1,69900,1,1,69900,2]}),(1,{6:[0,70100,1]}),
                               (1,{6:[0,70000]}),(1,{6:[None,69900,2]}),(1,{6:None})):
            parts = tape.columns(fixture())
            record = list(parts["book"][index])
            for field,value in settings.items():
                record[field] = value
            parts["book"][index] = tuple(record)
            with self.subTest(index=index,settings=settings), self.assertRaises(ValueError):
                tape.restore(parts,SYMBOL)

    def test_reject_mixed_stocks_hidden_fields_and_crossed_market(self):
        wrong = [dict(tick(0),side=False), dict(tick(0),symbol="000660"),
                 dict(tick(0),other="private"), dict(tick(0),exchange_ts=START+1000),
                 dict(tick(0),volume=2), dict(tick(0),price=True), book(0,0), book(0,11),
                 dict(book(0),asks=[[69900,2]]), dict(book(0),asks=[[70300,1],[70100,1]]),
                 dict(book(0),bids=[[69900,1],[69900,2]]), tick(86400000)]
        for item in wrong:
            with self.subTest(item=item), self.assertRaises(ValueError):
                tape.validate([book(0),item])
        with self.assertRaises(ValueError):
            tape.validate([tick(10),tick(1)])
        self.assertEqual(tape.validate([dict(tick(0),exchange_ts=START+999)]),(SYMBOL,"2026-12-21"))

    def test_sampling_throttles_only_books(self):
        rows = [book(0),book(99),tick(99),book(100),tick(100),book(180),book(201,2,1)]
        clone = deepcopy(rows)
        for limit in (1,5,10):
            subset = list(tape.sample(rows,limit,100))
            self.assertEqual([r["ts"]-START for r in subset],[0,99,100,100,201])
            self.assertEqual([len(subset[i]["bids"]) for i in (0,2,4)],[limit,limit,min(2,limit)])
            self.assertEqual(tape.restore(tape.columns(subset),SYMBOL),subset)
        self.assertEqual(rows,clone)
        for invalid in ((2,100),(True,0),(5,1),(10,True)):
            with self.assertRaises(ValueError):
                list(tape.sample(rows,*invalid))

    def test_partial_edge_buckets_retain_last_observation_not_a_fabricated_close(self):
        rows = [tick(200,3),tick(300,2,70500),tick(700,1,69000),tick(1000,7),tick(60100,1)]
        bars = tape.columns(rows)["bar"]
        self.assertEqual(bars[0],(1000,START,START+700,70000,70500,69000,69000,6,3))
        self.assertEqual(bars[1],(1000,START+1000,START+1000,70000,70000,70000,70000,7,1))
        self.assertEqual(bars[-2],(60000,START,START+1000,70000,70500,69000,70000,13,4))
        self.assertEqual(bars[-1][1:3],(START+60000,START+60100))
        self.assertEqual(len(bars),5)

    def test_edge_fragments_cannot_inject_replay_events(self):
        rows = fixture()
        parts = tape.columns(rows)
        parts["bar"] = [(0,1,2,3,4,5,6,7,8)]
        self.assertEqual(tape.restore(parts,SYMBOL),rows)
        with self.assertRaises(ValueError):
            tape.restore({"bar":parts["bar"]},SYMBOL)

    def test_no_wildcard_paths_and_quoted_filenames(self):
        for name in ("*.parquet","abc?.parquet","[file].parquet"):
            with self.assertRaises(ValueError):
                tape._name(Path(name))
        self.assertIn("O''Brien",tape._name(Path("O'Brien.parquet")))


@skipUnless(find_spec("_duckdb"),"Parquet integration needs _duckdb")
class Parquet(TestCase):
    def test_both_codecs_all_streams_and_no_overwrite(self):
        rows = fixture()
        parts = tape.columns(rows)
        with TemporaryDirectory() as folder,tape.engine() as db:
            for codec,expected in (("none","UNCOMPRESSED"),("zstd","ZSTD")):
                recovered = {}
                for kind,records in parts.items():
                    path = Path(folder)/f"연구'자료-{kind}-{codec}.parquet"
                    tape.write(db,path,kind,records,codec)
                    recovered[kind] = tape.read(db,path,kind)
                    self.assertEqual(recovered[kind],records)
                    compression = db.execute("SELECT DISTINCT compression FROM parquet_metadata(?)",
                                             [str(path)]).fetchall()
                    self.assertEqual(compression,[(expected,)])
                    with self.assertRaises(ValueError):
                        tape.write(db,path,kind,records,codec)
                self.assertEqual(tape.restore(recovered,SYMBOL),rows)
