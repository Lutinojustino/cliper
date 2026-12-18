# Cliper

Programa que gera cortes verticais (9:16) de lives automaticamente: detecta os melhores momentos, enquadra a webcam, legenda palavra a palavra e monta título e descrição prontos para postar.

## História

- **v1 (junho/2026)** — primeira versão, pública neste repositório. Motor único (`motor.py`), busca de lives na Twitch/Kick com as chaves do próprio usuário.
- **v2 (atual)** — código reorganizado em módulos (transcrição, seleção de candidatos, áudio, vídeo e fontes), entrada única por link ou arquivo local. A v2 é a ferramenta usada no serviço de clipagem do Covil do Lutino e fica em repositório privado.

## Como usar a v1

Windows: rode `Instalar Cliper.cmd` e siga o `LEIA-ME.txt`.

## Segurança

Nenhuma chave vai no código: Client ID/Secret de Twitch/Kick são cadastrados pelo usuário na interface e ficam só no PC dele.

## Licença

MIT — veja o arquivo LICENSE.
