py.install_sources(
    [
        'iter_completed.py',
        'retry.py',
        '_sync_decorator.py',
        '__init__.py',
    ],
    subdir : 'portage/util/futures',
    pure : not native_extensions
)

subdir('executor')
subdir('_asyncio')
