import inspect
from telegram.request import HTTPXRequest
print('sign:', inspect.signature(HTTPXRequest.__init__))
print('doc:\n', HTTPXRequest.__init__.__doc__)
print('attrs:', [a for a in dir(HTTPXRequest) if 'timeout' in a.lower() or 'proxy' in a.lower()])
