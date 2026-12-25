"""Assertions shared by offline tests of shared-list deliveries."""
import shared_addon as A


def recipient(call):
    """Check the Telegram destination before comparing logical recipients."""
    chat = call.args[0]
    if chat == A.OWNER_CHAT:
        assert chat < 0
        assert call.kwargs['message_thread_id'] == A.OWNER_THREAD > 0
        return A.OWNER_ID
    assert chat > 0 and chat != A.OWNER_ID
    assert 'message_thread_id' not in call.kwargs
    return chat
