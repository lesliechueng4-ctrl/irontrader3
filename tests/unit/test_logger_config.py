import logging
import unittest
from uuid import uuid4

from logging.handlers import RotatingFileHandler

import logger_config


class LoggerConfigTest(unittest.TestCase):
    def test_loggers_share_single_file_handler(self):
        first = logger_config.setup_logger(f"test.logger.{uuid4().hex}")
        second = logger_config.setup_logger(f"test.logger.{uuid4().hex}")

        self.assertEqual(first.handlers, second.handlers)
        self.assertEqual(len(first.handlers), 2)

    def test_pytest_does_not_write_production_log_file(self):
        # 测试里的假数据不能混进 logs/irontrader.log
        logger = logger_config.setup_logger(f"test.logger.{uuid4().hex}")
        self.assertFalse(any(isinstance(h, RotatingFileHandler) for h in logger.handlers))
        self.assertTrue(any(isinstance(h, logging.NullHandler) for h in logger.handlers))

    def test_rotating_limits_are_positive(self):
        self.assertGreater(logger_config.LOG_MAX_BYTES, 0)
        self.assertGreater(logger_config.LOG_BACKUP_COUNT, 0)

    def test_repeated_message_filter_rate_limits_exact_duplicates(self):
        message_filter = logger_config._RepeatedMessageFilter(window_sec=60)
        first = logging.LogRecord(
            "provider", logging.ERROR, __file__, 1, "source failed", (), None
        )
        duplicate = logging.LogRecord(
            "provider", logging.ERROR, __file__, 2, "source failed", (), None
        )
        different = logging.LogRecord(
            "provider", logging.ERROR, __file__, 3, "another failure", (), None
        )

        self.assertTrue(message_filter.filter(first))
        self.assertFalse(message_filter.filter(duplicate))
        self.assertTrue(message_filter.filter(different))


if __name__ == "__main__":
    unittest.main()
