from typing import Literal

BrowserAction = Literal['open', 'read', 'click', 'scroll', 'highlight', 'clear_highlight', 'navigate', 'back',
                        'list_tabs', 'open_tab', 'select_tab', 'close_tab', 'close',
                        'show_section', 'start_tour', 'resume_tour', 'pause_tour']
BrowserCommandAction = Literal[BrowserAction, 'next_section', 'finish_tour']
