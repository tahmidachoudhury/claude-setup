#!/bin/zsh
# type_answer.sh board|terminal <workspace ref> ...: type an approved answer into a Claude
# session. The checks live in type_answer.py; its docstring says how to call it.
exec python3 "${0:A:h}/type_answer.py" "$@"
