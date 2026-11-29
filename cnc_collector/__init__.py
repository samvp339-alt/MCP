"""CNC データ収集ツール。

FOCAS2（Fwlib32.dll）で CNC GUIDE / 実機からデータを取得し、ローカル HTTP で提供する。
Fwlib32.dll が 32bit のため、MCP サーバとは別プロセスの 32bit Python で動かす。
標準ライブラリだけで動くようにしている（32bit 環境にパッケージを入れなくてよい）。
"""
