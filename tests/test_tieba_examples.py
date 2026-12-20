import unittest
from astrbot_plugin_today_learning.tieba_examples import rank


class RankTests(unittest.TestCase):
    def test_cross_topic(self):
        row=dict(platform="bili",sample=dict(technique="数字单位"),dialogues=[["买了三斤","够吃半年"]])
        offers=rank({"a":row,"b":row},"排队两次",lambda _:1,[],{},1)
        self.assertEqual(len(offers),1)
        key=offers[0]["id"]
        for prior,scores in [([key],{}),([],{key:-1})]:
            self.assertNotEqual(rank({"a":row,"b":row},"排队两次",lambda _:1,prior,scores,1)[0]["id"],key)
        self.assertEqual(rank({"a":row},"排队两次",lambda _:0,[],{},2),[])
        self.assertEqual(rank({"a":row},"早安",lambda _:1,[],{},2),[])
