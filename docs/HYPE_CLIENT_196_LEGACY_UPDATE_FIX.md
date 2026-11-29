# HYPE Client 1.9.6 — atualização sem substituir o Bootstrap

## Diagnóstico confirmado nos JARs recebidos em 29/11/2026

- Bootstrap 1.9.6 (Fabric ID hypebootstrap) instala hypeclient de um JAR seed empacotado no próprio Bootstrap. O seed contém HYPE Client R7.19-ALPHA7-PREVIEW10.0.42.
- O arquivo hype-hypeclient(6).jar recebido é byte a byte idêntico ao seed SHA-256 be5e1b2bbd505ed54788e92d2268f3acbefcf2b5d3f6ed9b4dc9a90b358a91e7. Ele NÃO é a versão 10.0.43 previamente enviada ao site.
- O Bootstrap atual usa PermissionSync para seis módulos de permissão: Pokédex, Breed Calculator, Campo de Batalha, Battle AI, Auto Ovos, Extended Battle UI. O ID hypeclient não pertence a essa lista; configurar o servidor para retornar hypeclient na API privada geraria erro no Bootstrap.
- O catálogo assinado do Bootstrap usa a chave pública Ed25519 MCowBQYDK2VwAyEAdCDp8AwxCIKTm4OIJKhO/37OGa/hWus1S7WLOdWgzMY=.
- O Client já instalado, no entanto, tem seu próprio autoatualizador que consulta GET /hype-updates/manifest.properties e aceita apenas a chave pública **diferente** MCowBQYDK2VwAyEAmC+/PJEh4q/O+WTqQdR6Z1fQibpKTy9zn0qYcuMQx/o=.
- Portanto, **o Bootstrap não precisa ser reempacotado**, mas ativar só o catálogo assinado do Bootstrap NÃO atualiza os Clients já instalados. A publicação tem de alimentar o manifesto que o Client já consome.
- No banco do site, o upload mais recente hypeclient (PREVIEW10.0.43) foi retirado de distribuição (library_upload=false, bootstrap_retired), por isso não recebe selo ativo. Retirada administrativa não deve ser desfeita silenciosamente.

## Correção proposta nesta branch

Com opt-in inicial, o upload do próximo JAR Fabric hypeclient:
1. valida o JAR (ID, metadados, Java updater, tamanho, CRC e SHA-256) e grava no Storage privado;
2. publica, sem botão adicional, manifesto com assinatura Ed25519 compatível com o **HYPE Client existente** e URL imutável /hype-updates/releases/hypeclient-rN.jar;
3. o Client existente identifica a nova release e instala após fechamento do Minecraft, mantendo backup. No PC limpo o Bootstrap instala o Client seed primeiro, que então usa o próprio autoatualizador;
4. arquivos antigos permanecem no armazenamento privado para histórico; a URL pública só entrega a versão atual. Mod restrito nunca entra neste canal.

**A ofuscação não é exigida** e não é realizada pelo servidor. O arquivo assinado/publicado é exatamente o upload. A assinatura assegura a autenticidade; não esconde código.

## Ativação única no Render (não enviar segredo para GitHub, ChatGPT ou clientes)

- HYPE_CLIENT_LEGACY_AUTO_ENABLED=1
- HYPE_CLIENT_LEGACY_SIGNING_PRIVATE_KEY_PEM_B64= (PEM PKCS8 Ed25519 base64 correspondente à chave pública antiga do Client)

A chave privada **deve corresponder exatamente** à chave pública embutida no Client 10.0.42; a chave do Bootstrap não serve. Não criar uma nova chave aleatória esperando que os Clients antigos a aceitem. Sem a chave privada antiga, este canal não pode ser habilitado para os Clients já distribuídos sem reinstalação inicial autorizada.

As flags de catálogo automático do Bootstrap HYPE_AUTO_SIGNED_CATALOG_ENABLED e HYPE_AUTO_SIGNED_DOWNLOADS_ENABLED **não são necessárias** para o Client antigo e não devem ser ativadas para tentar resolver seu update — elas expõem um canal público multi-mod que não contempla permissões por cargo.

Antes de liberar, verificar as permissões e integridade de outros mods e executar teste ponta a ponta com Client 10.0.42 para 10.0.43/mais recente em Minecraft Fabric 1.21.1, confirmando que o JAR muda somente após fechar e abrir o jogo. Verificar também renovação de token/instalação dos seis mods privados.

## Estado de teste

Testes Python: envio único, assinatura contra chave pinada, download íntegro, recusa de chave errada/ausente, mod privado não publicado, revogação e atualização SHA/version. Teste de jogo real e acesso ao Render ainda não foram realizados nesta branch. Não declarar distribuição ativa para jogadores antes desses testes e da configuração segura da chave.
