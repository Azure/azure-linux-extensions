"""Tests for main/HttpUtil.py."""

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
    import HttpUtil as http_module
    from common import CommonVariables

try:
    import urlparse as urlparser
except ImportError:
    import urllib.parse as urlparser


class _Logger(object):
    def __init__(self):
        self.messages = []

    def log(self, message, *args):
        self.messages.append(message)

    def text(self):
        return "\n".join(str(message) for message in self.messages)


class _Config(object):
    def __init__(self, values):
        self.values = values

    def get(self, key):
        return self.values.get(key)


class _Waagent(object):
    def __init__(self, config):
        self.config = config
        self.MyDistro = None

    def GetMyDistro(self):
        return "distro"

    def ConfigurationProvider(self, path):
        if isinstance(self.config, Exception):
            raise self.config
        return _Config(self.config)


class _Response(object):
    def __init__(self, status, body=b"", headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}

    def read(self):
        return self.body

    def getheaders(self):
        return list(self.headers.items())

    def getheader(self, name):
        return self.headers.get(name)


class _Httplib(object):
    """Replaces http.client: records connections and returns one response."""

    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.connections = []
        fake = self

        class _Connection(object):
            def __init__(self, kind, *args, **kwargs):
                self.kind = kind
                self.args = args
                self.timeout = kwargs.get("timeout")
                self.tunnel = None
                self.requests = []
                self.closed = False
                fake.connections.append(self)

            def set_tunnel(self, host, port):
                self.tunnel = (host, port)

            def request(self, method, url, body, headers):
                if fake.error is not None:
                    raise fake.error
                self.requests.append((method, url, body, headers))

            def getresponse(self):
                return fake.response

            def close(self):
                self.closed = True

        self.HTTPConnection = lambda *a, **k: _Connection("http", *a, **k)
        self.HTTPSConnection = lambda *a, **k: _Connection("https", *a, **k)


SASURI = urlparser.urlparse(
    "https://account.blob.core.windows.net/vhds/disk.vhd?sig=abc")


class HttpUtilTests(unittest.TestCase):
    def setUp(self):
        self._reset_singleton()
        self.addCleanup(self._reset_singleton)

    def _reset_singleton(self):
        http_module.HttpUtil._HttpUtil__instance = None

    def _http_util(self, config=None, httplib=None):
        self._reset_singleton()
        patch_attr(self, http_module, "waagent", _Waagent(config or {}))
        if httplib is not None:
            patch_attr(self, http_module, "httplibs", httplib)
        logger = _Logger()
        return http_module.HttpUtil(logger), logger

    def test_singleton_and_proxy_config(self):
        cases = [
            # name, waagent config, expected (host, port), log text
            ("proxy read from the agent config",
             {"HttpProxy.Host": "proxy", "HttpProxy.Port": "3128"},
             ("proxy", "3128"), "Creating HttpUtil"),
            ("no proxy configured", {}, (None, None), "Creating HttpUtil"),
            ("config provider fails", ValueError("old agent"), (None, None),
             "Failed to construct ConfigurationProvider"),
        ]
        for name, config, proxy, log_text in cases:
            util, logger = self._http_util(config)
            self.assertEqual(proxy, (util.proxyHost, util.proxyPort), name)
            self.assertIn(log_text, logger.text(), name)

            second_logger = _Logger()
            self.assertIs(util, http_module.HttpUtil(second_logger), name)
            self.assertIs(second_logger, util.logger, name)
            self.assertEqual(["Returning HttpUtil"], second_logger.messages,
                             name)

    def test_http_call_get_response(self):
        ok = _Response(201, b"\xef\xbb\xbfsnapshot body")
        cases = [
            # name, proxy host, isHostCall, responseBodyRequired, response,
            # request error, expected connection (kind, args, timeout,
            # tunnel), url, body
            ("host call uses plain http", None, True, True, ok, None,
             ("http", ("account.blob.core.windows.net",), 40, None),
             "/vhds/disk.vhd?sig=abc", "snapshot body"),
            ("blob call uses https", None, False, False, ok, None,
             ("https", ("account.blob.core.windows.net",), 10, None),
             "/vhds/disk.vhd?sig=abc", None),
            ("proxy without a port tunnels through the proxy", "proxy",
             False, False, ok, None,
             ("https", ("proxy", None), 10,
              ("account.blob.core.windows.net", 443)),
             "https://account.blob.core.windows.net:443/vhds/disk.vhd?sig=abc",
             None),
            ("request error with body", None, False, True, None,
             IOError("refused"), None, None, ""),
            ("request error without body", None, False, False, None,
             IOError("refused"), None, None, None),
        ]
        for (name, proxy_host, host_call, body_required, response, error,
             connection, url, body) in cases:
            httplib = _Httplib(response, error)
            util, logger = self._http_util(
                {"HttpProxy.Host": proxy_host}, httplib)

            result = util.HttpCallGetResponse(
                "PUT", SASURI, "data", {"h": "v"},
                responseBodyRequired=body_required, isHostCall=host_call)

            self.assertEqual(4 if body_required else 3, len(result), name)
            created = httplib.connections[0]
            if error is None:
                self.assertEqual(CommonVariables.success, result[0], name)
                self.assertIs(response, result[1], name)
                self.assertIsNone(result[2], name)
                self.assertEqual(connection, (created.kind, created.args,
                                              created.timeout, created.tunnel),
                                 name)
                self.assertEqual([("PUT", url, "data", {"h": "v"})],
                                 created.requests, name)
                self.assertTrue(created.closed, name)
            else:
                self.assertEqual(CommonVariables.error_http_failure,
                                 result[0], name)
                self.assertIsNone(result[1], name)
                self.assertIn("Failed to call http with error: refused",
                              result[2], name)
            if body_required:
                self.assertEqual(body, result[3], name)

    def test_call(self):
        cases = [
            # name, response, request error, expected result
            ("200 is success", _Response(200, b"ok"), None,
             CommonVariables.success),
            ("201 is success", _Response(201, b"\xef\xbb\xbfcreated"), None,
             CommonVariables.success),
            ("other status is returned", _Response(409, b"conflict"), None,
             409),
            ("no response without curl fallback", None, IOError("refused"),
             CommonVariables.error_http_failure),
        ]
        for name, response, error, expected in cases:
            util, logger = self._http_util({}, _Httplib(response, error))
            self.assertEqual(
                expected, util.Call("PUT", SASURI, "data", {"h": "v"}), name)
            if response is not None:
                self.assertIn("resp status: %d" % response.status,
                              logger.text(), name)
                self.assertIn("responseBody: " + response.body.decode(
                    "utf-8-sig"), logger.text(), name)
            else:
                self.assertIn("Http connection response is None",
                              logger.text(), name)


if __name__ == "__main__":
    unittest.main()
