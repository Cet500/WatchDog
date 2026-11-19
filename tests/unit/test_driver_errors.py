import unittest
import importlib.util
from http.client import RemoteDisconnected
from unittest.mock import patch

from watch_dog.checks import safe_probe


class HTTPDriverErrorTests(unittest.TestCase):
    def test_disconnect_before_http_response_is_a_connection_failure(self):
        for kind in ('http', 'clickhouse', 'elasticsearch'):
            with self.subTest(kind=kind), patch('watch_dog.checks.probe', side_effect=RemoteDisconnected('CANARY')):
                result = safe_probe(kind, {}, 1)
                self.assertEqual((result.status, result.reason_code), ('fail', 'connection_error'))
                self.assertNotIn('CANARY', result.detail)


@unittest.skipUnless(importlib.util.find_spec('pymysql') and importlib.util.find_spec('redis'),
                     'Driver error tests require the mysql and redis extras')
class DriverErrorTests(unittest.TestCase):
    def test_missing_optional_driver_is_a_result_not_second_exception(self):
        with patch('watch_dog.checks.probe',side_effect=ModuleNotFoundError('optional driver missing')):
            result=safe_probe('mysql',{},1)
            self.assertEqual(result.status,'unknown')
            self.assertEqual(result.reason_code,'dependency_missing')
            self.assertNotIn('optional driver missing',result.detail)

    def test_mysql_auth_and_connect_codes_are_distinct_without_raw_secret(self):
        import pymysql
        for code,reason in [(1045,'auth_failed'),(1044,'auth_failed'),(2003,'connection_error'),(2013,'connection_error')]:
            with self.subTest(code=code), patch('watch_dog.checks.probe',side_effect=pymysql.err.OperationalError(code,'CANARY_TEST_SECRET')):
                result=safe_probe('mysql',{},1)
                self.assertEqual(result.status,'fail')
                self.assertEqual(result.reason_code,reason)
                self.assertNotIn('CANARY_TEST_SECRET',result.detail)

    def test_redis_auth_connect_and_timeout_are_distinct(self):
        import redis
        for exc,reason in [(redis.exceptions.AuthenticationError('CANARY'),'auth_failed'),
            (redis.exceptions.AuthorizationError('CANARY'),'auth_failed'),
            (redis.exceptions.NoPermissionError('CANARY'),'auth_failed'),
            (redis.exceptions.ConnectionError('CANARY'),'connection_error'),
            (redis.exceptions.TimeoutError('CANARY'),'timeout')]:
            with self.subTest(reason=reason), patch('watch_dog.checks.probe',side_effect=exc):
                result=safe_probe('redis',{},1)
                self.assertEqual(result.status,'fail')
                self.assertEqual(result.reason_code,reason)
                self.assertNotIn('CANARY',result.detail)


if __name__=='__main__': unittest.main()
