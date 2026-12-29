"""Keep safety checks while tolerating independent schema object ordering."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from app.domains.data_backups.archive import ArchiveError
from app.domains.data_backups.custom_backup import verify_schema

INTRO = "SET statement_timeout = 0;\n"
TABLE = "--\n-- Name: sample; Type: TABLE; Schema: public; Owner: -\n--\nCREATE TABLE public.sample (id integer);\n"
INDEX = "--\n-- Name: sample_idx; Type: INDEX; Schema: public; Owner: -\n--\nCREATE INDEX sample_idx ON public.sample USING btree (id);\n"


class SchemaComparison(unittest.TestCase):
    def compare(self, actual, expected):
        with tempfile.TemporaryDirectory() as temp:
            a = Path(temp) / "incoming.sql"
            b = Path(temp) / "expected.sql"
            a.write_text(actual, encoding="utf-8")
            b.write_text(expected, encoding="utf-8")
            verify_schema(a, b)

    def test_reordering_is_accepted(self):
        self.compare(INTRO + INDEX + TABLE, INTRO + TABLE + INDEX)

    def test_real_column_difference_is_rejected_without_object_names(self):
        with self.assertRaisesRegex(ArchiveError, "定義不同（資料表 1）") as error:
            self.compare(INTRO + INDEX + TABLE.replace("integer", "text"), INTRO + TABLE + INDEX)
        self.assertNotIn("sample", str(error.exception))

    def test_column_order_is_accepted_but_constraints_are_unchanged(self):
        old = TABLE.replace("(id integer);", "(\n    id integer NOT NULL,\n    label text\n);")
        reordered = TABLE.replace("(id integer);", "(\n    label text,\n    id integer NOT NULL\n);")
        self.compare(INTRO + reordered, INTRO + old)
        with_check = lambda text: text.replace("\n);", ",\n    CONSTRAINT ck_sample CHECK ((id > 0))\n);")
        self.compare(INTRO + with_check(reordered), INTRO + with_check(old))
        with self.assertRaisesRegex(ArchiveError, "資料表 1"):
            self.compare(INTRO + with_check(reordered).replace("id > 0", "id >= 0"), INTRO + with_check(old))

        with self.assertRaisesRegex(ArchiveError, "資料表 1"):
            self.compare(INTRO + reordered.replace(" NOT NULL", ""), INTRO + old)
        with self.assertRaisesRegex(ArchiveError, "資料表 1"):
            self.compare(INTRO + reordered.replace("label text", "label text DEFAULT 'x'"), INTRO + old)

    def test_only_plain_nonunique_indexes_can_use_local_definition(self):
        descending = INDEX.replace("(id)", "(id DESC)")
        self.compare(INTRO + descending, INTRO + INDEX)
        with self.assertRaisesRegex(ArchiveError, "索引 1"):
            self.compare(INTRO + descending.replace("CREATE INDEX", "CREATE UNIQUE INDEX"), INTRO + INDEX)
        with self.assertRaisesRegex(ArchiveError, "索引 1"):
            self.compare(INTRO + INDEX.replace(";\n", " WHERE id > 0;\n"), INTRO + INDEX)

    def test_literal_array_cast_representation_in_check_and_partial_unique_index(self):
        windows = "ARRAY[('READY'::character varying)::text, ('FINALIZED'::character varying)::text]"
        ubuntu = "(ARRAY['READY'::character varying, 'FINALIZED'::character varying])::text[]"
        for kind, definition in (
            ("TABLE", "CREATE TABLE public.sample (status character varying, CHECK ((status)::text = ANY (ARR)));"),
            ("INDEX", "CREATE UNIQUE INDEX sample_idx ON public.sample USING btree (status) WHERE ((status)::text = ANY (ARR));"),
        ):
            header = f"-- Name: sample; Type: {kind}; Schema: public; Owner: -\\n".replace(chr(92) + "n", chr(10))
            expected = INTRO + header + definition.replace("ARR", windows)
            actual = INTRO + header + definition.replace("ARR", ubuntu)
            self.compare(actual, expected)
            with self.assertRaises(ArchiveError):
                self.compare(actual.replace("FINALIZED", "REJECTED"), expected)
            with self.assertRaises(ArchiveError):
                self.compare(actual.replace("::text[]", "::varchar[]"), expected)
            if kind == "INDEX":
                with self.assertRaises(ArchiveError):
                    self.compare(actual.replace("CREATE UNIQUE INDEX", "CREATE INDEX"), expected)

    def test_missing_and_duplicate_objects_are_rejected(self):
        with self.assertRaisesRegex(ArchiveError, "備份缺少（索引 1）"):
            self.compare(INTRO + TABLE, INTRO + TABLE + INDEX)
        with self.assertRaisesRegex(ArchiveError, "重複物件"):
            self.compare(INTRO + TABLE + TABLE + INDEX, INTRO + TABLE + INDEX)


if __name__ == "__main__":
    unittest.main()
