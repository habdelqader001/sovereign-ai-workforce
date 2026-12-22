"""Reading documents of any kind for a job: type detection, parsers, pictures of pages, search index.

`box/` is the code that touches a file's bytes; it runs in the parser sandbox. The modules beside it
run in the API process and only ever handle what the sandbox wrote.
"""
