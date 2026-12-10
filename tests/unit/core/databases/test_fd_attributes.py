import cantools
import pytest

from can_explorer.core.databases.fd_attributes import bitrate_switch_of, is_fd_message

DBC = """VERSION ""
BS_:
BU_: ECU
BO_ 256 Classic: 8 ECU
 SG_ A : 0|8@1+ (1,0) [0|255] "" ECU
BO_ 257 FdDefault: 16 ECU
 SG_ B : 0|8@1+ (1,0) [0|255] "" ECU
BO_ 258 FdNoBrs: 16 ECU
 SG_ C : 0|8@1+ (1,0) [0|255] "" ECU
BO_ 259 FdShort: 8 ECU
 SG_ D : 0|8@1+ (1,0) [0|255] "" ECU
BA_DEF_ BO_ "VFrameFormat" ENUM "StandardCAN","ExtendedCAN","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","StandardCAN_FD","ExtendedCAN_FD";
BA_DEF_ BO_ "CANFD_BRS" ENUM "0","1";
BA_DEF_DEF_ "VFrameFormat" "StandardCAN";
BA_DEF_DEF_ "CANFD_BRS" "{default}";
BA_ "VFrameFormat" BO_ 257 14;
BA_ "VFrameFormat" BO_ 258 14;
BA_ "VFrameFormat" BO_ 259 14;
BA_ "CANFD_BRS" BO_ 258 0;
"""


def load(default='1'):
    return cantools.database.load_string(DBC.replace('{default}', default), 'dbc')


def test_is_fd_message():
    database = load()
    assert not is_fd_message(database.get_message_by_name('Classic'))
    assert is_fd_message(database.get_message_by_name('FdShort'))  # FD by frame format, even with 8 bytes


@pytest.mark.parametrize('default, expected', [('1', True), ('0', False)])
def test_bitrate_switch_follows_canfd_brs(default, expected):
    database = load(default)
    assert bitrate_switch_of(database.get_message_by_name('FdNoBrs'), database) is False  # Set on the message
    assert bitrate_switch_of(database.get_message_by_name('FdDefault'), database) is expected  # Attribute default
    assert bitrate_switch_of(database.get_message_by_name('Classic'), database) is False
    # Without the database (and its attribute default), the caller's default applies
    assert bitrate_switch_of(database.get_message_by_name('FdDefault')) is True
    assert bitrate_switch_of(database.get_message_by_name('FdDefault'), default=False) is False
