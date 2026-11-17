import importlib.util
import unittest


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('watch_dog.policies'),'policies not implemented')

    def test_search_zero_empty_underfilled_complete(self):
        from watch_dog.policies import evaluate_search
        for indexed,expected,status in [(0,0,'ok'),(0,20,'fail'),(2,20,'warn'),(20,20,'ok')]:
            with self.subTest(indexed=indexed,expected=expected):
                self.assertEqual(evaluate_search(indexed,expected,.5).status,status)

    def test_mail_pending_and_heartbeat(self):
        from watch_dog.policies import evaluate_mail,evaluate_heartbeat,evaluate_queue
        self.assertEqual(evaluate_mail(0,0).status,'ok')
        self.assertEqual(evaluate_mail(0,1).status,'fail')
        self.assertEqual(evaluate_queue(10,20,20).status,'warn')
        for age,status in [(None,'fail'),(2,'ok'),(31,'fail')]:
            self.assertEqual(evaluate_heartbeat(age,30).status,status)


if __name__=='__main__': unittest.main()
