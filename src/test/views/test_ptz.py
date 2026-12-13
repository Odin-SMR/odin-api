import pyarrow as pa
import pytest

from odinapi.views.read_ptz import get_ptz, prefix_names


@pytest.fixture(autouse=True)
def archive(mocker):
    s3 = mocker.patch("odinapi.views.read_ptz.s3fs.S3FileSystem").return_value
    s3.cat_file.side_effect = FileNotFoundError
    return s3


class TestPTZ:
    def test_prefix_pseudo(self):
        # This is a psuedo test that confirms theories assumed in implementation.

        # prev_file_in_bucket = "s3://odin-zpt/ac1/341/341fcd5c.ac1.parquet"
        # file_in_bucket = "s3://odin-zpt/ac1/342/342009ec.ac1.parquet"
        # next_file_in_bucket = "s3://odin-zpt/ac1/342/34206025.ac1.parquet"
        first_scanid_in_file = 13992239357
        last_scanid_in_file = 13992591241
        # prev_stw_accordin_to_prev_file_name = 0x341FCD5C << 4
        first_stw_according_to_file_name = 0x342009EC << 4
        last_stw_according_to_next_file_name = 0x34206025 << 4
        assert first_scanid_in_file > first_stw_according_to_file_name
        assert last_scanid_in_file > first_stw_according_to_file_name
        assert first_scanid_in_file < last_stw_according_to_next_file_name
        assert last_scanid_in_file < last_stw_according_to_next_file_name

    def test_prefix(self):
        scanid = 13992239357
        [this_prefix, prev_prefix] = prefix_names(scanid)
        assert this_prefix == "342"
        assert prev_prefix == "341"

    def test_ptz_cannot_find_data(self, mocker):
        dataset_mock = mocker.patch("odinapi.views.read_ptz.ds.dataset")
        dataset_mock.side_effect = FileNotFoundError
        ptz = get_ptz("AC1", 0, 0, 0, 0)
        assert ptz is None

    @pytest.fixture
    def ptz(self):
        t = pa.array([1e-3, 100 + 1e-3, 2 + 1e-4])
        z = pa.array([1, 2, 3])
        p = pa.array([1000 + 1e-10, 500 + 1e-11, 1e-10])
        names = ["t", "z", "p"]
        return pa.Table.from_arrays([t, z, p], names=names)

    def test_ptz(self, ptz, mocker, archive):
        table = mocker.Mock()
        table.to_table.return_value = ptz
        dataset = mocker.patch("odinapi.views.read_ptz.ds.dataset")
        dataset.return_value = table
        ptz = get_ptz("AC1", 0, 1, 2, 3)
        archive.cat_file.assert_not_called()
        if ptz:
            assert ptz["Temperature"] == [1e-3, 100 + 1e-3, 2], "3 fractional digits"
            assert ptz["Altitude"] == [1000, 2000, 3000], "scaling from km to m"
            assert ptz["Pressure"] == [
                100000 + 1e-8,
                50000,
                1e-8,
            ], "scaling to hPa, 8 fractional digits"
            assert ptz["MJD"] == 1
            assert ptz["Latitude"] == 2
            assert ptz["Longitude"] == 3
        else:
            assert False

    @pytest.fixture
    def empty_ptz(self):
        obj = [{"t": [], "p": [], "z": []}]
        return pa.Table.from_pylist(obj).filter([False])

    def test_no_match(self, empty_ptz, mocker, archive):
        table = mocker.Mock()
        table.to_table.return_value = empty_ptz
        dataset = mocker.patch("odinapi.views.read_ptz.ds.dataset")
        dataset.return_value = table
        ptz = get_ptz("AC1", 0, 1, 2, 3)
        assert ptz is None
        archive.cat_file.assert_called_once_with("odin-zpt/1858/11/ZPT_0.nc")

    @pytest.mark.parametrize("parquet_hit", [True, False])
    def test_v4_explicit_backend_with_other_log(
        self, mocker, archive, test_client, ptz, parquet_hit
    ):
        # PostgreSQL looks up this FM2 scan's log on AC1 even when v4 requests AC2.
        mocker.patch(
            "odinapi.views.views.get_scan_log_data", return_value={"ScanID": [42]}
        )
        mocker.patch(
            "odinapi.views.views.get_geoloc_info", return_value=(57024.0, 2, 1, 2)
        )
        dataset = mocker.patch("odinapi.views.read_ptz.ds.dataset")
        dataset.return_value.to_table.return_value = (
            ptz if parquet_hit else ptz.slice(0, 0)
        )
        response = test_client.get("/rest_api/v4/ptz/2015-01-02/AC2/2/42/")
        assert response.status_code == 200 and bool(response.json) == parquet_hit
        archive.cat_file.assert_not_called()
