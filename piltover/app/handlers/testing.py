from piltover.app.handlers.auth import send_code, _validate_phone
from piltover.db.models import SentCode
from piltover.enums import ReqHandlerFlags
from piltover.tl.functions.auth import SendCode
from piltover.tl.types.auth import SentCode as TLSentCode
from piltover.worker import MessageHandler

handler = MessageHandler("testing")


@handler.on_request(SendCode, ReqHandlerFlags.AUTH_NOT_REQUIRED)
async def send_code_test(request: SendCode):
    result = await send_code(request)
    if isinstance(result, TLSentCode):
        await SentCode.filter(phone_number=_validate_phone(request.phone_number)).update(code=22222)

    return result
