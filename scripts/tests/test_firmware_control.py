"""HT1 v3 conformance against the real C parser, with independent packed CRC."""
import copy
import os
from pathlib import Path
import select
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib

import controller_link as link
from profile_io import load_profile


def independent_crc(profile):
    programs = link.wire_programs(profile['programs'])
    size = 130 + sum(26 + 10*len(p['steps']) for p in programs)
    words = [size//2, int(profile.get('sound', True)), int(profile.get('data_output', False)), len(programs), 0]
    for c in profile['channels']:
        words.extend(int(c[k]) for k in ('enabled','minutes','target_c','lead_s','pwm_period_s'))
    for channel in (1,2):
        values = link.wire_models(profile)[channel]
        words.append(values[0])
        for value in values[1:]: words.extend((value & 65535, value >> 16))
    for p in programs:
        words.extend(struct.unpack('<7H',p['name'].encode().ljust(14,b'\0')))
        control = p.get('control',{})
        words.extend((p['channel'],p['pwm_period_s'],len(p['steps']),
            control.get('heater_response_s',15),control.get('integral_time_s',300),
            round(control.get('coast_allowance_c',2)*4)))
        for step in p['steps']:
            words.append(step["target_c"] | ((300-step["trip_c"]) << 8))
            words.extend(step[k] for k in ('hold_min','max_power_pct','ramp_cutoff_delta_c','approach_power_pct'))
    return zlib.crc32(struct.pack(f'<{len(words)}H',*words))


class Bridge:
    in_waiting = 0
    def __init__(self, binary):
        self.process = subprocess.Popen([str(binary),'--uart'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    def write(self,data): return self.process.stdin.write(data)
    def flush(self): self.process.stdin.flush()
    def read(self,size):
        if self.process.poll() is not None: raise RuntimeError(self.process.stderr.read().decode())
        ready,_,_ = select.select([self.process.stdout],[],[],.1)
        return os.read(self.process.stdout.fileno(),size) if ready else b''
    def close(self):
        self.process.terminate(); self.process.wait(timeout=5)
        for stream in (self.process.stdin,self.process.stdout,self.process.stderr): stream.close()


@unittest.skipUnless(shutil.which('cc'), 'Requires C compiler')
class FirmwareControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='heating-control-v3-')
        cls.binary = Path(cls.temp.name)/'controller'
        host = Path(__file__).resolve().parents[2]/'firmware/tests/host'
        subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-Wno-int-to-pointer-cast',
            '-Wno-array-parameter','-I',str(host),str(host/'test_controller.c'),'-o',str(cls.binary)],check=True)
    @classmethod
    def tearDownClass(cls): cls.temp.cleanup()
    def setUp(self):
        self.bridge = Bridge(self.binary)
        self.addCleanup(self.bridge.close)
        self.profile = load_profile(Path(__file__).resolve().parent/'fixtures/programs-v3.toml')
        self.caps = link.info(self.bridge)
    def test_bundle_crc_readback_start_stop_and_restore(self):
        b = self.bridge
        self.assertEqual((self.caps['protocol'],self.caps['schema']),(5,5))
        self.assertEqual(self.caps['config_capacity'],1024)
        self.assertEqual(link.bundle_crc(self.profile),independent_crc(self.profile))
        saved = link.upload_bundle(b,self.profile,mode='save',caps=self.caps)
        readback = link.read_bundle(b,caps=self.caps)
        self.assertEqual(readback['programs'],link.wire_programs(self.profile['programs']))
        for channel in (1,2): self.assertEqual(link.diag(b,channel)['channel'],channel)
        started = link.start_program(b,self.profile,'Photores80',caps=self.caps)
        self.assertEqual(started['status']['running'],1)
        self.assertEqual(started['status']['mode'],0)
        with self.assertRaises(RuntimeError): link.start_program(b,self.profile,'Sold240',caps=self.caps)
        self.assertTrue(link.stop_session(b)['verified'])
        changed = copy.deepcopy(self.profile)
        changed['programs'][0]['steps'][0].update(target_c=75, max_power_pct=70,ramp_cutoff_delta_c=25,approach_power_pct=12)
        started = link.start_program(b,changed,'Photores80',caps=self.caps)
        self.assertTrue(started['uploaded'])
        self.assertEqual(started['state']['saved_hash'],saved['hash'])
        self.assertEqual(link.diag(b,1)['target_c'],75)
        link.stop_session(b)
        self.assertEqual(link.restore_saved(b)['active_hash'],saved['hash'])
    def test_budget_accepts_many_short_programs_or_long_program(self):
        for count, steps in ((24,1),(1,86)):
            profile = copy.deepcopy(self.profile)
            profile['programs'] = [{'name':f'P{i}','channel':1,'pwm_period_s':2,
                'steps':[{'target_c':80,'hold_min':1,'max_power_pct':60,
                    'ramp_cutoff_delta_c':j%40,'approach_power_pct':10} for j in range(steps)]} for i in range(count)]
            result = link.upload_bundle(self.bridge,profile,mode='apply',caps=self.caps)
            self.assertEqual(result['hash'],independent_crc(profile))
            self.assertEqual(link.read_bundle(self.bridge,caps=self.caps)['programs'],link.wire_programs(profile['programs']))
    def test_exact_capacity_and_host_and_mcu_overflow_rejection(self):
        profile=copy.deepcopy(self.profile)
        profile['programs']=[{'name':f'P{i}','channel':1,'pwm_period_s':2,
            'steps':[{'target_c':80,'hold_min':1} for _ in range(n)]} for i,n in enumerate((76,1,1,1))]
        self.assertEqual(link.program_memory(profile['programs']),1024)
        saved=link.upload_bundle(self.bridge,profile,mode='save',caps=self.caps)
        profile['programs'][0]['steps'].append({'target_c':80,'hold_min':1})
        with self.assertRaisesRegex(ValueError,'память'): link.upload_bundle(self.bridge,profile,caps=self.caps)
        self.assertEqual(link.config_state(self.bridge)['active_hash'],saved['hash'])
        state=link.config_state(self.bridge)
        link.exchange(self.bridge,'CBEGIN',[55,5,24,state['revision']])
        with self.assertRaisesRegex(RuntimeError,'память'):
            link.exchange(self.bridge,'CPROG',[55,1,'TooBig',1,2,86,15,300,8])
        link.exchange(self.bridge,'CABORT',[55])
    def test_missing_step_and_bad_stage_are_rejected_without_apply(self):
        b=self.bridge; state=link.config_state(b)
        link.exchange(b,'CBEGIN',[42,5,1,state['revision']])
        settings=[int(c[k]) for c in self.profile['channels'] for k in link.POWER_FIELDS]
        link.exchange(b,'CSET',[42,*settings,1,1])
        for ch,values in link.wire_models(self.profile).items(): link.exchange(b,'CMODEL',[42,ch,*values])
        link.exchange(b,'CPROG',[42,1,'TwoStages',1,2,2,15,300,8])
        link.exchange(b,'CSTEP',[42,1,1,60,15,100,20,10,100])
        with self.assertRaisesRegex(RuntimeError,'не все'): link.exchange(b,'CCHECK',[42])
        with self.assertRaises(RuntimeError): link.exchange(b,'CSTEP',[42,1,2,160,15,10,20,50,200])
        link.exchange(b,'CSTEP',[42,1,2,160,15,80,30,20,200])
        self.assertEqual(link.exchange(b,'CCHECK',[42])[2],15)
        link.exchange(b,'CABORT',[42])
        self.assertEqual(link.config_state(b)['active_hash'],state['active_hash'])
