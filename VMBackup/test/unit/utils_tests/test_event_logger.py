"""Tests for main/Utils/EventLoggerUtil.py (synchronous mode)."""

import json
import os
import re
import shutil
import sys
import tempfile
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:
    from StringIO import StringIO
except ImportError:
    from io import StringIO

from test.helpers.tools import patch_attr
from Utils import EventLoggerUtil as el
from Utils.LogHelper import LoggingConstants

CHUNK_HEADER = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z \[(\d+)/(\d+)\] ")

EventLogger = el.EventLogger


class _Logger(object):
    def __init__(self):
        self.messages = []

    def log(self, message, *args):
        self.messages.append(message)


class EventLoggerTests(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.events = os.path.join(self.root, "Events")
        os.makedirs(self.events)
        self.logger = _Logger()
        patch_attr(self, sys, "stdout", StringIO())
        patch_attr(self, EventLogger, "_instance", None)
        patch_attr(self, el, "logger", self.logger)

    def _event_files(self):
        return sorted(name for name in os.listdir(self.events)
                      if name.endswith(".json"))

    def _read_events(self, name):
        with open(os.path.join(self.events, name)) as handle:
            return json.load(handle)

    def test_get_instance(self):
        first = EventLogger.GetInstance(self.logger, self.events, 1)
        self.assertIs(first, EventLogger.GetInstance(_Logger(), "", 0))
        self.assertTrue(first.event_logging_enabled)
        self.assertTrue(os.path.isdir(os.path.join(self.events, "Temp")))
        self.assertIn("severity level setting is 1", self.logger.messages[0])

        EventLogger._instance = None
        self.assertIsNone(EventLogger.GetInstance(None, self.events, 1),
                          "constructor errors are swallowed")

        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        disabled = EventLogger.GetInstance(self.logger, "", 0)
        disabled.trace_message("Error", "dropped")
        disabled.dispose()
        self.assertFalse(disabled.event_logging_enabled)
        self.assertTrue(disabled.disposed)
        self.assertEqual(1, len(self.logger.messages))

    def test_trace_message(self):
        limit = LoggingConstants.MaxMessageLengthPerEvent
        long_message = "".join(chr(97 + i % 26) for i in range(6000))

        def raise_error(message):
            raise ValueError("queue")

        cases = [
            # name, severity setting, level, message, current length,
            # error count, log_event override, expected queued, expected
            # parts in current_message, still enabled
            ("Verbose logged at level 0", 0, "Verbose", "v", 0, 0, None,
             0, ["[Verbose]:\tv "], True),
            ("Info below the Warning setting is dropped", 2, "Info", "i", 0,
             0, None, 0, [], True),
            ("Warning appends to the current event", 2, "Warning", "w", 0, 0,
             None, 0, ["[Warning]:\tw "], True),
            ("full current event is queued first", 2, "Warning", "w",
             limit, 0, None, 1, ["[Warning]:\tw "], True),
            ("long Error message is split into chunks", 0, "Error",
             long_message, 0, 0, None, 2, ["[3/3]"], True),
            ("a queueing error is counted", 0, "Error", "e", 0, 0,
             raise_error, 0, [], True),
            ("more than 10 errors disable event logging", 0, "Error", "e", 0,
             10, raise_error, 0, [], False),
        ]
        for (name, setting, level, message, current_len, errors, log_event,
             queued, parts, enabled) in cases:
            logger = EventLogger(self.events, setting)
            previous = "p" * current_len
            logger.current_message = previous
            logger.current_message_len = current_len
            logger.event_logging_error_count = errors
            if log_event:
                logger.log_event = log_event
            logger.trace_message(level, message)

            self.assertEqual(queued, logger.event_queue.qsize(), name)
            events = [logger.event_queue.get()["Message"]
                      for _ in range(queued)]
            if previous:
                self.assertEqual([previous], events, name)
                self.assertNotIn(previous, logger.current_message, name)
            if len(message) > LoggingConstants.MaxMessageLenLimit:
                self._assert_chunks(events + [logger.current_message], level,
                                    message, name)
            if parts:
                for part in parts:
                    self.assertIn(part, logger.current_message, name)
            else:
                self.assertEqual("", logger.current_message, name)
            self.assertEqual(enabled, logger.event_logging_enabled, name)
            if log_event:
                self.assertEqual(errors + 1, logger.event_logging_error_count,
                                 name)

    def _assert_chunks(self, texts, level, message, name):
        # Rebuild the message from the "<time> [i/n] " chunks, in order.
        pieces = CHUNK_HEADER.split("".join(texts))
        self.assertEqual("", pieces[0], name)
        total = len(pieces) // 3
        self.assertEqual([(str(i), str(total)) for i in range(1, total + 1)],
                         list(zip(pieces[1::3], pieces[2::3])), name)
        rebuilt = "".join(pieces[3::3])
        stamp = rebuilt.split("\t", 1)[0]
        self.assertTrue(re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?$",
                                 stamp), name)
        self.assertEqual("%s\t[%s]:\t%s \n" % (stamp, level, message),
                         rebuilt, name)

    def test_process_and_dispose(self):
        def full_folder(logger):
            logger.space_available_in_event_directory = 0
            with open(os.path.join(self.events, "old.json"), "w") as handle:
                handle.write("[]")

        cases = [
            # name, setup, expected event messages written, space left
            ("pending message is written on dispose",
             lambda logger: None, ["hello"], None),
            ("full event folder drops the events", full_folder, [], 0),
            ("file larger than the free space is dropped",
             lambda logger: setattr(
                 logger, "space_available_in_event_directory", 1),
             [], 0),
        ]
        for name, setup, written, space in cases:
            for entry in os.listdir(self.events):
                os.remove(os.path.join(self.events, entry))
            logger = EventLogger(self.events, 0)
            logger.update_properties("task-1")
            logger.current_message = "hello"
            setup(logger)
            logger.dispose()

            events = []
            for event_file in self._event_files():
                events.extend(self._read_events(event_file))
            self.assertEqual(written, [e["Message"] for e in events], name)
            for event in events:
                self.assertEqual("task-1", event["OperationId"], name)
                self.assertEqual("Info", event["EventLevel"], name)
            if space is not None:
                self.assertEqual(
                    space, logger.space_available_in_event_directory, name)
            self.assertTrue(logger.disposed, name)
            self.assertFalse(logger.event_logging_enabled, name)
            self.assertFalse(os.path.exists(logger.temporary_directory), name)

            logger.event_queue.put({"Message": "late"})
            logger.dispose()
            self.assertEqual(1, logger.event_queue.qsize(),
                             name + ": second dispose does nothing")


if __name__ == "__main__":
    unittest.main()
