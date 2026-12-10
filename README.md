# TDH Estoque

Bot Telegram para cadastro e controle de estoque da TDH.

## Configuração no Railway

1. Conecte este repositório a um serviço Railway.
2. Adicione um banco PostgreSQL ao projeto.
3. Configure `BOT_TOKEN` com o token do bot @tdhestoquebot.
4. Configure `DATABASE_URL` com a variável de conexão do PostgreSQL. No Railway, use a referência `${'{'}{Postgres.DATABASE_URL}{'}'}` e ajuste `Postgres` caso o serviço tenha outro nome.
5. O processo de inicialização já está definido no `Procfile`.

Opcional: `LOW_STOCK_LIMIT=2` (padrão: 2).

As tabelas são criadas automaticamente na primeira inicialização. Nunca coloque o token do bot no código ou no GitHub.

## Recursos

- Cadastro manual de categorias.
- Cadastro de produtos por tamanho e cor, com código automático TDH-000001.
- Entrada e saída com bloqueio de estoque negativo.
- Consulta de estoque, busca `/buscar termo`, histórico e relatórios.
- Alerta quando uma variação tiver 2 unidades ou menos.
