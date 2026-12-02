import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('register', Path(__file__).parents[1] / 'scripts/register.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
ID = '1234567890abcdef'
Q = [{'id':'intro','label':'介绍','type':'text','required':True}]
FORM = {'event':{'id':'uuid','title':'活动','status':'open'},'questions':Q,'formVersion':1}
class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.client=m.Client('http://localhost:8097',Path(self.tmp.name))
    def tearDown(self): self.tmp.cleanup()
    def test_first_save_requires_real_form_review(self):
        with patch.object(self.client,'call',return_value=FORM) as call:
            with self.assertRaises(m.ApiError) as ctx:self.client.save(ID,{'intro':'我'},'13900000002')
            self.assertEqual(ctx.exception.code,'FORM_REVIEW_REQUIRED')
            self.assertEqual(call.call_count,1)
    def test_changed_questions_do_not_silently_reuse_old_answers(self):
        kept,changed=m.reconcile(Q,[{**Q[0],'label':'不同的问题'}],{'intro':'旧答案'})
        self.assertEqual(kept,{})
        self.assertEqual(changed,['intro'])
    def test_new_optional_form_version_is_carried_automatically(self):
        m.write_private(self.client.context_path(ID),FORM)
        current={**FORM,'formVersion':2,'questions':Q+[{'id':'optional','label':'可选','type':'text','required':False}]}
        with patch.object(self.client,'call',side_effect=[current,{'result':{'saved':True,'expiresAt':'later'}}]) as call:
            self.assertTrue(self.client.save(ID,{'intro':'我'},'13900000002')['saved'])
            self.assertEqual(call.call_args_list[-1].args[1]['formVersion'],2)
            self.assertEqual(call.call_args_list[-1].args[0],'/api/public/events/phone-draft')
            self.assertEqual(call.call_args_list[-1].args[1]['phone'],'+8613900000002')
    def test_lost_response_reuses_the_idempotency_key(self):
        m.write_private(self.client.context_path(ID),FORM)
        sent=[]
        def call(path,payload,**kwargs):
            if path.endswith('/get'):return FORM
            sent.append(payload['operationKey'])
            if len(sent)==1:raise OSError('response lost')
            return {'result':{'saved':True,'expiresAt':'later'}}
        with patch.object(self.client,'call',side_effect=call):
            with self.assertRaises(OSError):self.client.save(ID,{'intro':'我'},'13900000002')
            self.assertTrue(self.client.save(ID,{'intro':'我'},'13900000002')['saved'])
            self.assertTrue(self.client.save(ID,{'intro':'我'},'+8613900000002')['saved'])
        self.assertEqual(sent[0],sent[1])
        self.assertEqual(sent[1],sent[2])
    def test_form_state_is_isolated_by_environment(self):
        other=m.Client('https://example.test',Path(self.tmp.name))
        m.write_private(self.client.context_path(ID),FORM)
        self.assertNotEqual(other.context_path(ID),self.client.context_path(ID))
        self.assertFalse(other.context_path(ID).exists())
        self.assertFalse((self.client.root/'session.json').exists())
    def test_existing_phone_stops_without_fallback(self):
        m.write_private(self.client.context_path(ID),FORM)
        with patch.object(self.client,'call',side_effect=[FORM,m.ApiError('REGISTRATION_EXISTS_USE_MINIAPP','请前往小程序修改')]) as call:
            with self.assertRaises(m.ApiError) as ctx:self.client.save(ID,{'intro':'我'},'13900000002')
            self.assertEqual(ctx.exception.code,'REGISTRATION_EXISTS_USE_MINIAPP')
            self.assertEqual(call.call_count,2)
    def test_status_does_not_read_an_account(self):
        with patch.object(self.client,'call',side_effect=[FORM,{'canSave':True}]) as call:
            self.assertTrue(self.client.status(ID,'13900000002')['canSave'])
            self.assertEqual(call.call_args_list[-1].args[0],'/api/public/events/phone-draft/check')
    def test_invalid_phone_is_rejected_before_network(self):
        with patch.object(self.client,'call') as call:
            with self.assertRaises(m.ApiError):self.client.save(ID,{'intro':'我'},'bad')
            call.assert_not_called()
    def test_attachments_are_completed_in_miniapp(self):
        questions=Q+[{'id':'file','label':'附件','type':'attachment','required':True}]
        kept,changed=m.reconcile(questions,questions,{'intro':'我'})
        self.assertEqual(kept,{'intro':'我'})
        self.assertEqual(changed,[])
        with self.assertRaises(m.ApiError) as ctx:m.reconcile(questions,questions,{'intro':'我','file':['someone-elses-id']})
        self.assertEqual(ctx.exception.code,'ATTACHMENTS_USE_MINIAPP')
    def test_missing_success_receipt_is_not_reported_as_saved(self):
        m.write_private(self.client.context_path(ID),FORM)
        with patch.object(self.client,'call',side_effect=[FORM,{'result':{'expiresAt':'later'}}]):
            with self.assertRaises(m.ApiError) as ctx:self.client.save(ID,{'intro':'我'},'13900000002')
            self.assertEqual(ctx.exception.code,'SAVE_NOT_CONFIRMED')
    def test_requests_never_reuse_legacy_credentials(self):
        m.write_private(self.client.root/'session.json',{'accessToken':'legacy-token','refreshToken':'legacy-refresh'})
        client=m.Client('http://localhost:8097',Path(self.tmp.name))
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self):return b'{"canSave":true}'
        with patch.object(m.urllib.request,'urlopen',return_value=Response()) as call:
            client.call('/api/public/events/phone-draft/check',{'eventId':'test','phone':'+8613900000002'})
            self.assertIsNone(call.call_args.args[0].get_header('Authorization'))
            self.assertEqual(call.call_count,1)
if __name__=='__main__':unittest.main()
