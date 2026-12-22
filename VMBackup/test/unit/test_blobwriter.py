"""Tests for main/blobwriter.py."""

import os
import sys
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from test.helpers.tools import linux_only_module_stubs, patch_attr

with linux_only_module_stubs():
    import blobwriter as bw
    from common import CommonVariables

URI = "https://account.blob.core.windows.net/logs/status.txt?sig=abc"
SUCCESS = CommonVariables.success
ERROR = CommonVariables.error
MB = 1024 * 1024


class _HUtil(object):
    def __init__(self):
        self.messages = []

    def log(self, message, *args):
        self.messages.append(message)

    def text(self):
        return "\n".join(str(message) for message in self.messages)


class _Response(object):
    def __init__(self, status, blob_type=None, length=None):
        self.status = status
        self.headers = {"x-ms-blob-type": blob_type, "Content-Length": length}

    def getheaders(self):
        return list(self.headers.items())

    def getheader(self, name):
        return self.headers.get(name)


def _blob(blob_type, length):
    return _Response(200, blob_type, str(length))


class _Http(object):
    """Replaces HttpUtil: pops queued answers and records PUT requests."""

    puts = []
    put_results = []
    gets = []

    def __init__(self, hutil):
        pass

    def Call(self, method, sasuri_obj, data, headers, fallback_to_curl=False):
        _Http.puts.append((sasuri_obj.query.split("&comp=")[-1]
                           if "&comp=" in sasuri_obj.query else None,
                           dict(headers), data))
        result = _Http.put_results.pop(0) if _Http.put_results else SUCCESS
        if isinstance(result, Exception):
            raise result
        return result

    def HttpCallGetResponse(self, method, sasuri_obj, data, headers=None):
        answer = _Http.gets.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SUCCESS, answer, None


def _summary(put):
    comp, headers, data = put
    kind = headers.get("x-ms-page-write", headers.get("x-ms-blob-type"))
    if comp == "properties":
        kind = headers["x-ms-blob-content-length"]
    return (comp, kind, headers.get("x-ms-range"),
            None if data is None else len(data))


class BlobWriterTests(unittest.TestCase):
    def setUp(self):
        self.hutil = _HUtil()
        self.telemetry = []
        _Http.puts = []
        _Http.put_results = []
        _Http.gets = []
        patch_attr(self, bw, "HttpUtil", _Http)
        patch_attr(self, bw.BlobWriter, "blobEmptyDetails", {})
        patch_attr(self, bw.HandlerUtil.HandlerUtility,
                   "add_to_telemetery_data",
                   staticmethod(lambda key, value: self.telemetry.append(key)))

    def _reset(self, gets=(), put_results=()):
        self.hutil.messages = []
        del self.telemetry[:]
        _Http.puts = []
        _Http.gets = list(gets)
        _Http.put_results = list(put_results)
        bw.BlobWriter.blobEmptyDetails.clear()

    def test_write_blob(self):
        cases = [
            # name, uri, writes, GET answers, PUT results, PUT summaries,
            # upload error telemetry, log text
            ("no URI", None, 1, [], [], [], 0, "bloburi is None"),
            ("non-empty blob is refused once checked", URI, 2,
             [_blob("BlockBlob", 10)], [], [], 0,
             "Cannot perform write operation on a non empty blob"),
            ("empty block blob is written", URI, 1,
             [_blob("BlockBlob", 0), _blob("BlockBlob", 0)], [SUCCESS],
             [(None, "BlockBlob", None, 5)], 0, "blob written succesfully"),
            ("block blob write fails three times", URI, 1,
             [_blob("BlockBlob", 0), _blob("BlockBlob", 0)], [ERROR] * 3,
             [(None, "BlockBlob", None, 5)] * 3, 3, "blob failed to write"),
            ("block blob write raises", URI, 1,
             [_blob("BlockBlob", 0), _blob("BlockBlob", 0)],
             [RuntimeError("io")] * 3, [(None, "BlockBlob", None, 5)] * 3, 3,
             "Failed to committing the log"),
            ("page blob is cleared then written", URI, 1,
             [_blob("PageBlob", 512), _blob("PageBlob", 512)], [],
             [("page", "clear", "bytes=0-511", None),
              ("page", "update", "bytes=0-511", 512)], 0,
             "page-blob written succesfully"),
        ]
        for (name, uri, writes, gets, results, puts, errors,
             text) in cases:
            self._reset(gets, results)
            writer = bw.BlobWriter(self.hutil)
            for _ in range(writes):
                writer.WriteBlob("hello", uri)
            self.assertEqual(puts, [_summary(put) for put in _Http.puts],
                             name)
            self.assertEqual([], _Http.gets, name)
            self.assertEqual(errors, len(self.telemetry), name)
            self.assertIn(text, self.hutil.text(), name)

    def test_write_page_blob(self):
        limit = 10 * MB
        cases = [
            # name, message, blob length, PUT results, PUT summaries,
            # last page content, upload error telemetry
            ("message is padded to 512 bytes", "abc", 1024, [],
             [("page", "update", "bytes=0-511", 512)],
             "abc".ljust(512), 0),
            ("blob is resized for a bigger message", "x" * 600, 512, [],
             [("properties", 1024, None, None),
              ("page", "update", "bytes=0-1023", 1024)], None, 0),
            ("tail is kept when resize fails", "a" * 512 + "b" * 512, 512,
             [ERROR, SUCCESS],
             [("properties", 1024, None, None),
              ("page", "update", "bytes=0-511", 512)], "b" * 512, 0),
            ("message is capped at 10 MB in 4 MB pages",
             "h" * 512 + "t" * limit, limit, [],
             [("page", "update", "bytes=0-4194303", 4 * MB),
              ("page", "update", "bytes=4194304-8388607", 4 * MB),
              ("page", "update", "bytes=8388608-10485759", 2 * MB)],
             "t" * (2 * MB), 0),
            ("bigger blob raises the cap", "m" * (limit + 512),
             limit + 1024, [],
             [("page", "update", "bytes=0-4194303", 4 * MB),
              ("page", "update", "bytes=4194304-8388607", 4 * MB),
              ("page", "update", "bytes=8388608-10486271", 2 * MB + 512)],
             None, 0),
            ("failed page write retries", "abc", 512, [ERROR] * 3,
             [("page", "update", "bytes=0-511", 512)] * 3, None, 3),
            ("unreadable blob length", "abc", "n/a", [], [], None, 3),
        ]
        for name, message, length, results, puts, last, errors in cases:
            self._reset(put_results=results)
            bw.BlobWriter(self.hutil).WritePageBlob(
                message, URI, bw.BlobProperties("PageBlob", length))
            self.assertEqual(puts, [_summary(put) for put in _Http.puts],
                             name)
            if last is not None:
                self.assertEqual(last, _Http.puts[-1][2], name)
            self.assertEqual(errors, len(self.telemetry), name)

    def test_blob_helpers(self):
        def props(value):
            if value is None:
                return None
            return (value.blobType, value.contentLength)

        def clear(length):
            return lambda writer: writer.ClearPageBlob(
                URI, bw.BlobProperties("PageBlob", length))

        page_clear = ("page", "clear", "bytes=0-1023", None)
        cases = [
            # name, call, GET answers, PUT results, result, PUT summaries
            ("clear page blob", clear(1024), [], [], None, [page_clear]),
            ("clear retries on failure", clear(1024), [], [ERROR] * 3, None,
             [page_clear] * 3),
            ("clear skips an empty blob", clear(0), [], [], None, []),
            ("clear with unreadable length", clear("n/a"), [], [], None, []),
            ("properties of a blob",
             lambda writer: props(writer.GetBlobProperties(URI)),
             [_blob("BlockBlob", 7)], [], ("BlockBlob", "7"), []),
            ("properties of a missing blob",
             lambda writer: props(writer.GetBlobProperties(URI)),
             [_Response(404)], [], None, []),
            ("properties without a response",
             lambda writer: props(writer.GetBlobProperties(URI)),
             [None], [], None, []),
            ("properties retry after an error",
             lambda writer: props(writer.GetBlobProperties(URI)),
             [RuntimeError("io"), _blob("PageBlob", 512)], [],
             ("PageBlob", "512"), []),
            ("properties give up after three errors",
             lambda writer: props(writer.GetBlobProperties(URI)),
             [RuntimeError("io")] * 3, [], None, []),
            ("resize to an unaligned size",
             lambda writer: writer.try_resize_page_blob(URI, 100), [], [],
             False, []),
            ("resize succeeds",
             lambda writer: writer.try_resize_page_blob(URI, 1024), [], [],
             True, [("properties", 1024, None, None)]),
            ("resize fails",
             lambda writer: writer.try_resize_page_blob(URI, 1024), [],
             [ERROR], False, [("properties", 1024, None, None)]),
            ("resize raises",
             lambda writer: writer.try_resize_page_blob(URI, 1024), [],
             [RuntimeError("io")], False, [("properties", 1024, None, None)]),
            ("page blob counts as empty",
             lambda writer: writer.VerifyIfBlobIsEmpty(URI),
             [_blob("PageBlob", 512)], [], True, []),
            ("zero-length block blob is empty",
             lambda writer: writer.VerifyIfBlobIsEmpty(URI),
             [_blob("BlockBlob", 0)], [], True, []),
            ("block blob with content is not empty",
             lambda writer: writer.VerifyIfBlobIsEmpty(URI),
             [_blob("BlockBlob", 5)], [], False, []),
            ("emptiness without a URI",
             lambda writer: writer.VerifyIfBlobIsEmpty(None), [], [], True,
             []),
        ]
        for name, call, gets, results, expected, puts in cases:
            self._reset(gets, results)
            self.assertEqual(expected, call(bw.BlobWriter(self.hutil)), name)
            self.assertEqual(puts, [_summary(put) for put in _Http.puts],
                             name)
            self.assertEqual([], _Http.gets, name)


if __name__ == "__main__":
    unittest.main()
