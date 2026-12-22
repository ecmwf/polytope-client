# polytope-client

[![Static Badge](https://github.com/ecmwf/codex/raw/refs/heads/main/Project%20Maturity/incubating_badge.svg)](https://github.com/ecmwf/codex/raw/refs/heads/main/Project%20Maturity)

This repository contains the source code and documentation of a Polytope client implemented in Python, which communicates with the RESTful API exposed by a Polytope server.

<!-- :warning: This project is BETA and will be experimental for the forseable future. Interfaces and functionality are likely to change, and the project itself may be scrapped. DO NOT use this software in any project/software that is operational. -->

> \[!IMPORTANT\]
> This software is **Incubating** and subject to ECMWF's guidelines on [Software Maturity](https://github.com/ecmwf/codex/raw/refs/heads/main/Project%20Maturity).

&nbsp;

## 1. Installation

Install the Polytope client with python3 (>= 3.10) and pip as follows:

```bash
python3 -m pip install --upgrade git+https://github.com/ecmwf-projects/polytope-client.git@master
# make sure the installed polytope executable is added to your PATH if willing to use the CLI
```

Or from PyPi (not yet available):

```bash
python3 -m pip install polytope-client
```

&nbsp;

## 2. Account creation

In order to access the API, you must first obtain an account for the Polytope server you intend to operate with. Ask the server administrator.

&nbsp;

## 3. API example

If using a username and password as credentials (as opposed to EmailKey or Bearer credentials, also supported by Polytope) it is recommended to set your username and password as environment variables before starting python:

```bash
export POLYTOPE_USERNAME=<your_account_name>
export POLYTOPE_PASSWORD=<your_account_password>
```

Start a python3 session to use the API.

```python
#!/usr/bin/env python3

from polytope.api import Client

help(Client)

# Instantiate and configure the client
# If using EmailKey or Bearer credentials, you can specify them in the Client constructor
# You can disregard these parameters if you have specified your credentials via environment 
# variables or configuration file
c = Client(user_email = 'johndoe@ecmwf.int',
           user_key = '4j3s3d34n4sn335jacf3n3d4f4g61635')

# List the available collections to retrieve from
c.list_collections()

request = {
    'stream': 'oper',
    'levtype': 'sfc',
    'param': '165.128/166.128/167.128',
    'step': '0',
    'time': '00/06/12/18',
    'date': '20150323',
    'type': 'an',
    'class': 'od',
    'expver': '0001',
    'domain': 'g'
}

# Retrieve data
c.retrieve('mars', request, 'output_api.grib')

# List the active requests
ids = c.list_requests()

# Revoke a request
c.revoke(ids[0])

# Append to an existing file
c.retrieve('mars', request, 'output_api.grib', append = True)

# Multiple retrieval
c.retrieve('mars', [request] * 3, 'output_api.grib')

# Asynchronous retrieval
r = c.retrieve('mars', request, 'output_api.grib',
               asynchronous = True)
r[0].describe()
r[0].download()

# Pointer retrieval
r = c.retrieve('mars', request, pointer = True)
print(r[0])

# Archive data from local file
c.archive('archive-collection', request, 'output_api.grib')

# Archive data from URL
c.archive('archive-collection', request, r[0]['location'])

# Revoke all requests
c.revoke('all')
```

### Extra HTTP headers

The Python client can attach additional HTTP headers to requests. This is intended only for non-secret, safe metadata/debug headers; do not use it for credentials, cookies, tokens, or other sensitive values.

Extra headers can be supplied directly to the constructor:

```python
from polytope.api import Client

c = Client(extra_headers={"Polytope-Mock-Roles": "beta:viewer"})
```

They can also be stored in the client configuration file:

```yaml
extra_headers:
  Polytope-Mock-Roles: beta:viewer
```

or provided with the `POLYTOPE_EXTRA_HEADERS` environment variable. The environment variable value must be a JSON object string mapping header names to values:

```bash
export POLYTOPE_EXTRA_HEADERS='{"Polytope-Mock-Roles":"beta:viewer"}'
```

Administrators can use this with server-side mocking/debug features, for example to test role-dependent behaviour with `Polytope-Mock-Roles: beta:viewer`.

Unsafe or request-controlled headers are rejected case-insensitively. This includes authentication headers, cookies, hop-by-hop/protocol headers, content/range/checksum headers, and proxy/attribution IP headers. Blocked examples include `Cookie`, `Set-Cookie`, `X-Forwarded-For`, `X-Real-IP`, `Forwarded`, and `X-Proxy-Protocol-Addr`.

### Compressed results

A Polytope server may compress a result and serve it with a `Content-Encoding`. The client decodes the stream while downloading it, so the file on disk is the same whether the result travelled compressed or not. Two options control this:

| Option | Values | Default | Meaning |
| --- | --- | --- | --- |
| `compression` | `auto`, `none`, `gzip`, `zstd` | `auto` | Codec advertised to the server. `auto` offers `zstd, gzip`, the codecs this client can decode, and falls back to `gzip` alone when the installed `urllib3` has no zstd decoder. `none` asks for uncompressed data. The codec a result is stored with is settled when the request is submitted, and an asynchronous `Result` remembers it so that its `download()` asks for the same one. |
| `decompress` | `True`, `False` | `True` | Whether to decompress the result while downloading it. With `False` the compressed stream is saved as received and the suffix of the codec the server used (`.gz` or `.zst`) is appended to the output file name; a result that was not compressed keeps the name asked for. Results appended to one file this way must all be served with the same compression; otherwise the download fails. |

A boolean option set through the environment, the `Client` constructor, `set_config` or a call accepts `true`, `1`, `false` and `0`, in any case, and refuses anything else, such as `yes`, instead of reading it as `False`. In the configuration file, write a YAML boolean.

A result must be a clean stream: bytes after the end of a gzip or zstd stream make the download fail instead of being ignored.

Both can be set per client, per call, in the configuration file, or through the environment:

```python
from polytope.api import Client

c = Client(compression='zstd')                       # for every request of this client
c.retrieve('ecmwf-mars', request, 'output.grib', compression = 'none')
c.retrieve('ecmwf-mars', request, 'output.covjson', decompress = False)  # writes output.covjson.gz or .zst
```

```yaml
compression: zstd
decompress: true
```

```bash
export POLYTOPE_COMPRESSION=zstd
export POLYTOPE_DECOMPRESS=False
polytope retrieve mars request.yaml output.covjson --compression gzip --no-decompress  # writes output.covjson.gz
```

zstd needs nothing installed by hand: `urllib3 >= 2.8.1` and `backports.zstd` (on Python before 3.14, which has `compression.zstd` in the standard library) are dependencies of this client, so every supported installation can decode zstd and `auto` advertises `zstd, gzip`.

`urllib3` 2.6 is the first version that decodes zstd with either of those two, and 2.8.1 fixes the decoding of gzip bodies made of several members, which is why that is the floor this client pins. `zstd` is only advertised when `urllib3` itself can decode it, which the client settles by asking `urllib3` which codecs it found decoders for: every response that is not a result (the JSON of a submission, a poll or an error) is decoded by `urllib3`, so a codec `urllib3` does not know would make those bodies unreadable. An installation that pushed `urllib3` below the pin therefore asks for `gzip` alone, with a warning.

Asking for `compression = 'zstd'` when `urllib3` cannot decode zstd is an error, and so is a result served with an encoding this client cannot decode (for example `br` or `deflate`): the client refuses rather than writing a file that is not what it claims to be.

With `pointer = True` no data is downloaded, and whatever fetches the `location` has to decode the result itself. `auto` therefore asks for uncompressed data; ask for `gzip` or `zstd` explicitly if your downloader decodes `Content-Encoding`. The `contentLength` is then the size of the *compressed* result. The codec is settled at submission, so submit with `compression = 'none'` if you will ask an asynchronous `Result` for a pointer.

An interrupted download resumes from the compressed byte offset and keeps decoding where it left off, with no temporary files. If the server ignores the `Range` request, the output file is rewound and the download starts again. A connection that delivers nothing for a minute counts as interrupted. The client gives up after 10 attempts in a row that bring no new data. If a download with `append = True` fails, the output file is cut back to what it held before.

&nbsp;

## 4. CLI example

You can check the documentation of the CLI as follows.

```bash
polytope -h
```

```bash
# if using EmailKey or Bearer credentials, provide them as follows:
export POLYTOPE_USER_EMAIL=johndoe@ecmwf.int
export POLYTOPE_USER_KEY=4j3s3d34n4sn335jacf3n3d4f4g61635

# if using plain username and password as credentials, provide them as follows:
export POLYTOPE_USERNAME=<your_account_name>
export POLYTOPE_PASSWORD=<your_account_password>

polytope list config

polytope list credentials

polytope describe user

polytope list collections

polytope retrieve mars -e "stream = oper, \
    levtype = sfc,
    param = 165.128/166.128/167.128,
    dataset = interim,
    step = 0,
    grid = 0.75/0.75,
    time = 00/06/12/18,
    date = 20110323/to/20110324,
    type = an,
    class = od,
    expver = 0001" output_cli.grib

du -sch output_cli.grib

# Or, if you prefer to specify your request in a separate file:

cat > request.yaml <<EOF
{
    'stream' : 'oper',
    'levtype' : 'sfc',
    'param' : '165.128/166.128/167.128',
    'dataset' : 'interim',
    'step' : '0',
    'grid' : '0.75/0.75',
    'time' : '00/06/12/18',
    'date' : '20110323/to/20110324',
    'type' : 'an',
    'class' : 'od',
    'expver' : '0001'
}
EOF

polytope retrieve mars request.yaml output_cli.grib

polytope list requests

polytope revoke 8071048e4a19f5140f0b40548dbddb76

polytope archive archive-collection request.yaml output_cli.grib

polytope revoke all
```

The following dialog shows an overview of the syntax of the CLI:

```bash

# High-level user commands

# global options:
# 
# -c --config-path
# -a --address
# -p --port
# -u --username
# -p --password
# -K --key-path
# -q --quiet
# -v --verbose
# --user-email
# --user-key
# --log-file
# --log-level
# -k --key
# -h --help


polytope set config <key> <value> [--global-opt value ...]

polytope unset config <key> | all [--global opts ...]

polytope list config [--global opts ...]



polytope set credentials <key> [<username>] [--global opts ...]

polytope unset credentials [<username>] [--global opts ...]

polytope list credentials



polytope retrieve <collection_name> <data.yaml> [<output_file>] [-A|--async] 
                            [-m|--max-attempts] [-P|--attempt-period] 
                            [--append] [--pointer] [--compression auto|none|gzip|zstd]
                            [--decompress|--no-decompress] [--global opts ...]

polytope retrieve <collection_name> -e <inline_request> [<output_file>] [-A|--async]
                            [-m|--max-attempts] [-P|--attempt-period] 
                            [--append] [--pointer] [--compression auto|none|gzip|zstd]
                            [--decompress|--no-decompress] [--global opts ...]

example of an inline request:

"stream=oper, type=an, class=ei, dataset = interim, levtype=sfc, param=165.128/166.128/167.128, time=00/06/12/18, date=2014-07-05/to/2014-07-06, step=0, grid=0.75/0.75"



polytope list requests [--global-opts ...]

polytope describe request <request_id> [--global-opts ...]

polytope revoke <request_id>|all [--global-opts ...]



# Low-level power-user commands

polytope login [<username>] [--login-password] [--key-type] [--global-opts ...]

polytope download <request_id> [<output_file>] [-A|--async] [-m|--max-attempts] 
                            [-P|--attempt-period] [--append] [--pointer] 
                            [--compression auto|none|gzip|zstd]
                            [--decompress|--no-decompress] [--global opts ...]

polytope archive <collection_name> <metadata.yaml> <input_url> [-m|--max-attempts] 
                            [-P|--attempt-period] [-A|--async] [--global opts ...]

polytope upload <request_id> <input_url> [-A|--async] [-m|--max-attempts]
                            [-P|--attempt-period] [--global opts ...]
```

## Acknowledgements

Past and current funding and support is listed in the adjoining [Acknowledgements](./ACKNOWLEDGEMENTS.rst).
