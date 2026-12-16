"""Import the platform adapters and TS builder used by the Windows desktop.
Run with the paths of the two pinned checkouts, in StreamGet, StreamCap order.
"""
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[1] / 'backend/live_vendor'
sg, sc = map(Path, sys.argv[1:3])
pins = [(sg,'016a8d6fbef4f5f14c0ec986dc3528c5a22235ab','StreamGet'),
        (sc,'e1e8dbf1657df58f363e6de7a9ce739c340dba55','StreamCap')]

def write(name, text):
    target = root/name
    target.parent.mkdir(parents=True, exist_ok=True)
    if name.endswith('.py'):
        compile(text, name, 'exec')
    target.write_text(text, encoding='utf-8', newline='\n')

def get(repo, path):
    return subprocess.check_output(['git','-C',str(repo),'show','HEAD:'+path]).decode('utf-8')

for repo, tag, name in pins:
    if subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD']).decode().strip()!=tag:
        raise RuntimeError('Unexpected source revision: '+name)
    write('licenses/'+name+'-LICENSE.txt', get(repo,'LICENSE'))
write('licenses/NOTICE.txt',"""RuiC VideoGrab | Live recording components
StreamGet by Hmily, MIT. https://github.com/ihmily/streamget
016a8d6fbef4f5f14c0ec986dc3528c5a22235ab
Selected adapters only. Removed unused JS/legacy functions and embedded cookies.
Omitted sample session and fingerprint parameters from stream adapters.
Use TLS verification and HTTP/1.1, and avoid diagnostic output with request data.
StreamCap by ihmily, Apache-2.0. https://github.com/ihmily/StreamCap
e1e8dbf1657df58f363e6de7a9ce739c340dba55
Adapted TS command builder, quality selection and source handling.
Removed filesystem input and infinite reconnect options. Process control, monitoring,
archive commits and UI are implemented by RuiC VideoGrab. See accompanying licenses.
""")
# Only the imported code is shipped. No auto-installers, external JS or sample credentials.
edits = {
    'requests/async_http.py': [(134,134,'        pass')],
    'platforms/douyin/live_stream.py': [(5,5,''),(29,29,"            'cookie': self.cookies or '',"),
                                         (75,75,"            'referer': 'https://live.douyin.com/' + web_rid,"),
                                         (78,79,''),
                                         (102,102,'        json_str = await async_req(api, proxy_addr=self.proxy_addr, headers=headers, follow_redirects=False)'),
                                         (104,104,'            raise ValueError("Empty room response")'),
                                         (246,246,''),(299,392,'')],
    'platforms/bilibili/live_stream.py': [(33,33,"            'cookie': self.cookies or '',")],
    'platforms/rednote/live_stream.py': [(20,20,'            "xy-common-params": "platform=iOS",')],
    'platforms/douyin/utils.py': [(4,4,''),(7,7,'from ... import utils'),(19,19,''),
        (25,27,''),(30,42,''),(85,88,''),(105,138,'')],
    'platforms/tiktok/live_stream.py': [(26,27,"            'cookie': self.cookies or '',"),
                                         (35,36,"            'cookie': self.cookies or '',")],
}
platforms = ['douyin','bilibili','kuaishou','rednote','tiktok','huya','douyu']
files = ['data.py','utils.py','requests/async_http.py','platforms/base.py',
         'platforms/douyin/ab_sign.py','platforms/douyin/utils.py']
for p in platforms:
    files.append('platforms/'+p+'/live_stream.py')
for pkg in ['','streamget/','streamget/platforms/','streamget/requests/','streamcap/','streamcap/video/'] + [
        'streamget/platforms/'+p+'/' for p in platforms]:
    write(pkg+'__init__.py','')
for name in files:
    lines = get(sg,'streamget/'+name).splitlines()
    for start,end,new in reversed(edits.get(name,[])):
        lines[start-1:end] = [new] if new else []
    body = '\n'.join(lines)+'\n'
    if name == 'requests/async_http.py':
        body=body.replace('verify: bool = False','verify: bool = True')
        body=body.replace('http2: bool = True','http2: bool = False')
        body=body.replace('http2: bool = False','http2: bool = False,\n        follow_redirects: bool = True',1)
        body=body.replace('client.get(url, headers=headers, follow_redirects=True)',
                          'client.get(url, headers=headers, follow_redirects=follow_redirects)')
    if name=='platforms/bilibili/live_stream.py':
        body='\n'.join(s[:len(s)-len(s.lstrip())]+'pass' if s.strip().startswith('print(') else s for s in body.splitlines())+'\n'
    if any(s in body.lower() for s in ('sessionid=', 'ttwid=1%', '__ac_nonce=', 'sid=session.', '"verifyfp":', 'execjs', 'cookie: session')):
        raise RuntimeError(name)
    write('streamget/'+name, '# StreamGet (MIT), adapted for RuiC. See live_vendor/licenses/NOTICE.txt.\n'+body)
for name in ['base.py','video/ts.py']:
    body=get(sc,'app/core/media/ffmpeg_builders/'+name)
    body=body.replace('rtmp,crypto,file,http,https,tcp,tls,udp,rtp,httpproxy','crypto,http,https,tcp,tls,httpproxy')
    body=body.replace('"-y",','"-n",').replace('"-map", "0",','"-map", "0:v:0", "-map", "0:a:0?",')
    body='\n'.join(line for line in body.splitlines() if not line.strip().startswith(
        ('"-reconnect', '"-re",','"-correct_ts_overflow",')))+'\n'
    write('streamcap/'+name, '# StreamCap (Apache-2.0), modified by RuiC. See live_vendor/licenses/NOTICE.txt.\n'+body)
