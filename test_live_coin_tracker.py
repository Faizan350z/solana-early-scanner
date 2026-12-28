import sqlite3
import unittest
from urllib.error import HTTPError, URLError
from unittest.mock import patch
import live_coin_tracker as t

M='0x'+'a'*40
P='0x'+'b'*40
Q='0x'+'c'*40
class TestLive(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.s=t.Store(self.db)
    def tearDown(self):
        self.db.close()
    def add(self):
        self.assertIn('Tracking added',t.command(self.s,f'/track bsc {M} .01 5 .008 .02',100))
        return self.s.states()[0]
    def test_retry_pacing_and_safe_diagnostic(self):
        err=URLError(TimeoutError("secret-token"))
        self.assertEqual(t.telegram_failure(err),"network timeout")
        self.assertEqual([t.retry_delay(i,err) for i in range(1,6)],[20,40,80,120,120])
        limited=HTTPError("https://example.com/secret-token",429,"private",{"Retry-After":"180"},None)
        self.assertEqual(t.retry_delay(1,limited),180)
        self.assertEqual(t.telegram_failure(limited),"HTTP 429 (rate-limited)")
        conflict=HTTPError("https://example.com/secret-token",409,"private",{},None)
        self.assertEqual(t.retry_delay(1,conflict),120)
        self.assertNotIn("secret-token",t.telegram_failure(conflict))
    def test_config(self):
        self.assertIsNone(t.config({}))
        env={'LIVE_TRACKER_ENABLED':'true','LIVE_TELEGRAM_BOT_TOKEN':'a','TELEGRAM_BOT_TOKEN':'a','TELEGRAM_CHAT_ID':'4','PAPER_DATABASE_URL':'db'}
        with self.assertRaises(ValueError): t.config(env)
        env['LIVE_TELEGRAM_BOT_TOKEN']='b'
        self.assertEqual(t.config(env),('b','4','db'))
    def test_track(self):
        a=self.add()
        t.update_market(self.s,a,dict(pool=P,price=.012,liquidity=1000,symbol='TEST'),110)
        self.s.save(a)
        self.assertIn('P/L $+1.00',t.command(self.s,'/status',111))
        self.assertIn('Already tracked',t.command(self.s,f'/watch bsc {M}',111))
        self.assertIn('removed',t.command(self.s,f'/stop bsc {M}',112))
        self.assertFalse(self.s.states())
    def test_address_limits(self):
        self.assertEqual(t.address('bsc','0x'+'A'*40),M)
        self.assertIsNone(t.address('solana',M))
        self.assertIn('Invalid',t.command(self.s,'/watch bsc junk',100))
        for c in 'abc':
            t.command(self.s,'/watch bsc 0x'+c*40,100)
        self.assertIn('limit',t.command(self.s,'/watch bsc 0x'+'d'*40,100))
    def test_market_pin(self):
        def row(pool,base,liq):
            return {'chainId':'bsc','baseToken':{'address':base},'pairAddress':pool,'priceUsd':'1','liquidity':{'usd':liq}}
        with patch.object(t,'request_json',return_value=[row(P,M,100),row(Q,M,200),row(P,Q,1000)]):
            self.assertEqual(t.market('bsc',M)['pool'],Q)
            self.assertEqual(t.market('bsc',M,P)['pool'],P)
    def test_thresholds(self):
        a=self.add()
        def obs(price,liq):return dict(pool=P,price=price,liquidity=liq,symbol='T')
        t.update_market(self.s,a,obs(.01,1000),100)
        t.update_market(self.s,a,obs(.007,700),115)
        self.assertEqual(set(a['alerts']),{'STOP','rapid','liq'})
        t.update_market(self.s,a,obs(.006,600),180)
        self.assertEqual(a['alerts']['rapid'],115)
        self.assertTrue(a['reviewed'])
    def test_auth_offset(self):
        def upd(i,sender,chat=42,date=100):
            return {'update_id':i,'message':{'from':{'id':sender},'chat':{'id':chat,'type':'private'},'date':date,'text':f'/watch bsc {M}'}}
        t.process_updates(self.s,[upd(1,43),upd(2,42,date=0)],'42',800)
        self.assertFalse(self.s.states())
        t.process_updates(self.s,[upd(3,42,date=800)],'42',800)
        self.assertEqual(self.s.offset(),4)
        self.assertEqual(len(self.s.states()),1)
        self.assertEqual(self.s.sql('SELECT COUNT(*) FROM live_outbox_v1').fetchone()[0],1)
        t.process_updates(self.s,[upd(3,42,date=800)],'42',800)
        self.assertEqual(self.s.sql('SELECT COUNT(*) FROM live_outbox_v1').fetchone()[0],1)
    def test_trade_sample(self):
        row={'id':'one','attributes':{'block_timestamp':'1970-01-01T00:01:30Z','from_token_address':M,'to_token_address':Q,'volume_in_usd':'300','tx_from_address':P}}
        with patch.object(t,'request_json',return_value={'data':[row,row]}):
            flow=t.trades('bsc',M,P,{'creator':P,'owners':[P]},1000,100)
        self.assertEqual(flow['rows'],1)
        self.assertEqual(flow['creator_sell'],300)
        self.assertEqual(flow['sell'],300)
        self.assertTrue(flow['creator_known'])
if __name__=='__main__': unittest.main()
