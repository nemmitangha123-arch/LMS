import requests
try:
    r = requests.get('http://127.0.0.1:5000/dashboard/admin')
    print('STATUS', r.status_code)
    print('LEN', len(r.text))
    print(r.text[:1000])
except Exception as e:
    print('ERROR', e)
