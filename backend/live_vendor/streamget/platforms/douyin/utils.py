# StreamGet (MIT), adapted for RuiC. See live_vendor/licenses/NOTICE.txt.
import re
import urllib.parse

import httpx

from ... import utils


class UnsupportedUrlError(Exception):
    pass


class DouyinUtils:
    HEADERS = {
        'user-agent': 'Mozilla/5.0 (Linux; Android 11; SAMSUNG SM-G973U) AppleWebKit/537.36 (KHTML, like Gecko) '
                      'SamsungBrowser/14.2 Chrome/87.0.4280.141 Mobile Safari/537.36',
        'accept-language': 'zh-CN,zh;q=0.8,zh-TW;q=0.7,zh-HK;q=0.5,en-US;q=0.3,en;q=0.2',
    }

    HEADERS_PC = {
        'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
                      'Chrome/121.0.0.0 Safari/537.36 Edg/121.0.0.0',
    }

    @staticmethod
    async def get_sec_user_id(url: str, proxy_addr: str | None = None, headers: dict | None = None) -> tuple | None:
        if not headers or all(k.lower() not in ['user-agent', 'cookie'] for k in headers):
            headers = DouyinUtils.HEADERS

        try:
            proxy_addr = utils.handle_proxy_addr(proxy_addr)
            async with httpx.AsyncClient(proxy=proxy_addr, timeout=15) as client:
                response = await client.get(url, headers=headers, follow_redirects=True)
                redirect_url = response.url
                if 'reflow/' in str(redirect_url):
                    match = re.search(r'sec_user_id=([\w_\-]+)&', str(redirect_url))
                    if match:
                        sec_user_id = match.group(1)
                        room_id = str(redirect_url).split('?')[0].rsplit('/', maxsplit=1)[1]
                        return room_id, sec_user_id
                    else:
                        raise RuntimeError("Could not find sec_user_id in the URL.")
                else:
                    raise UnsupportedUrlError("The redirect URL does not contain 'reflow/'.")
        except UnsupportedUrlError as e:
            raise e
        except Exception as e:
            raise RuntimeError(f"An error occurred: {e}")
        return None

    @staticmethod
    async def get_unique_id(url: str, proxy_addr: str | None = None, headers: dict | None = None) -> str | None:
        """Get unique_id from user profile"""
        if not headers or all(k.lower() not in ['user-agent', 'cookie'] for k in headers):
            headers = DouyinUtils.HEADERS

        try:
            proxy_addr = utils.handle_proxy_addr(proxy_addr)
            async with httpx.AsyncClient(proxy=proxy_addr, timeout=15) as client:
                response = await client.get(url, headers=headers, follow_redirects=True)
                redirect_url = str(response.url)
                if 'reflow/' in str(redirect_url):
                    raise UnsupportedUrlError("Unsupported URL")

                sec_user_id = redirect_url.split('?')[0].rsplit('/', maxsplit=1)[1]

                profile_response = await client.get(f'https://www.iesdouyin.com/share/user/{sec_user_id}',
                                                    headers=headers, follow_redirects=True)
                matches = re.findall(r'unique_id":"(.*?)","verification_type', profile_response.text)

                if matches:
                    unique_id = matches[-1]
                    return unique_id
                else:
                    raise RuntimeError("Could not find unique_id in the response.")

        except UnsupportedUrlError as e:
            raise e
        except Exception as e:
            raise RuntimeError(f"An error occurred: {e}")
        return None

