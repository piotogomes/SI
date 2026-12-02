#define _GNU_SOURCE
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <pthread.h>
#include <string.h>
#include <stdint.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/sysinfo.h>
#include <fcntl.h>
#include <unistd.h>

#define LINE_BUFFER 512

typedef struct
{
    uint32_t end;
    uint32_t id;
    uint32_t tamanho_total;
    uint32_t tamanho_conteudo;

} Header;

typedef struct s
{
    uint32_t end;
    uint32_t id;
    uint32_t tamanho_total;
    uint32_t tamanho_conteudo;
    uint8_t *conteudo;

} Bloco;

typedef struct BlocoLivre
{
    uint32_t end;
    uint32_t tamanho;
    struct BlocoLivre *prox;
    struct BlocoLivre *ant;
} BlocoLivre;
typedef struct
{
    uint32_t tamanho_mem;
    uint32_t mem_livre;
    int n_blocos;
    int max_blocos; 

    Bloco **vec_blocos;
    BlocoLivre *inicio_livres;
} Memoria;

void inicializar_memoria(Memoria *m)
{
    int max_blocos = (m->tamanho_mem / 4) + 16 + m->max_blocos; 
    m->max_blocos = max_blocos;
    m->vec_blocos = (Bloco **)calloc(max_blocos, sizeof(Bloco *));
    m->n_blocos = 0;
    m->mem_livre = m->tamanho_mem;
    m->inicio_livres = NULL;
}
int encontrar_menor_id_livre(Memoria *mem)
{
    for (int id = 1; id < mem->max_blocos; id++)
    {
        if (mem->vec_blocos[id] == NULL)
        {
            return id;
        }
    }
    return -1;
}

static int livre_vem_antes(BlocoLivre *a, BlocoLivre *b)
{
    return a->tamanho < b->tamanho || (a->tamanho == b->tamanho && a->end < b->end);
}

void inserir_bloco_livre_ordenado(Memoria *mem, BlocoLivre *novo)
{

    if (mem->inicio_livres == NULL)
    {
        mem->inicio_livres = novo;
        novo->prox = NULL;
        novo->ant = NULL;
        return;
    }

    if (livre_vem_antes(novo, mem->inicio_livres))
    {
        novo->prox = mem->inicio_livres;
        novo->ant = NULL;
        mem->inicio_livres->ant = novo;
        mem->inicio_livres = novo;
        return;
    }

    BlocoLivre *atual = mem->inicio_livres;
    while (atual->prox != NULL && livre_vem_antes(atual->prox, novo))
    {
        atual = atual->prox;
    }

    novo->prox = atual->prox;
    novo->ant = atual;

    if (atual->prox != NULL)
    {
        atual->prox->ant = novo;
    }
    atual->prox = novo;
}

static void desligar_livre(Memoria *mem, BlocoLivre *l)
{
    if (l->ant != NULL)
        l->ant->prox = l->prox;
    else
        mem->inicio_livres = l->prox;
    if (l->prox != NULL)
        l->prox->ant = l->ant;
}

static int comparar_por_end(const void *a, const void *b)
{
    const Bloco *x = *(const Bloco **)a;
    const Bloco *y = *(const Bloco **)b;
    if (x->end < y->end)
        return -1;
    if (x->end > y->end)
        return 1;
    return 0;
}

static Bloco **obter_blocos_ordenados(Memoria *mem, int *qtd)
{
    Bloco **ord = (Bloco **)malloc(sizeof(Bloco *) * (mem->max_blocos));
    int n = 0;
    for (int i = 0; i < mem->max_blocos; i++)
        if (mem->vec_blocos[i] != NULL)
            ord[n++] = mem->vec_blocos[i];
    qsort(ord, n, sizeof(Bloco *), comparar_por_end);
    *qtd = n;
    return ord;
}

void print_stats(Memoria *mem)
{
    printf("total:%u, memlivre:%u\n", mem->tamanho_mem, mem->mem_livre);
    for (int i = 0; i < mem->max_blocos; i++)
    {
        Bloco *p = mem->vec_blocos[i];
        if (p)
        {
            printf("end: %u, id: %u, tamtotal: %u, tam cont: %u pos: %d\n",
                   p->end, p->id, p->tamanho_total, p->tamanho_conteudo, i);
            // printf("conteudo: ");
            // for (uint32_t o = 0; o < p->tamanho_conteudo; o++)
            // {
            //     printf("%02X ", *(p->conteudo + o));
            // }
            // printf("\n");
        }
    }
    printf("---------------livres---------------\n");
    BlocoLivre *b = mem->inicio_livres;
    while (b)
    {
        printf("end: %u, tam: %u,\n", b->end, b->tamanho);
        b = b->prox;
    }
}

void salvar_img(char *arq, Memoria *mem)
{
    if (mem == NULL)
        return;

    int count = 0;
    Bloco **ord = obter_blocos_ordenados(mem, &count);
    size_t tamanho_arquivo = sizeof(uint32_t);
    for (int i = 0; i < count; i++)
    {
        Bloco *b = ord[i];
        while (b->tamanho_conteudo > 0 && b->conteudo[b->tamanho_conteudo - 1] == 0)
            b->tamanho_conteudo--;
        tamanho_arquivo += sizeof(Header) + b->tamanho_conteudo;
    }

    int fd = open(arq, O_RDWR | O_CREAT | O_TRUNC, 0666);
    if (fd == -1)
    {
        perror("Erro ao abrir arquivo de saída");
        free(ord);
        return;
    }
    if (ftruncate(fd, tamanho_arquivo) == -1)
    {
        perror("Erro na alocação");
        close(fd);
        free(ord);
        return;
    }

    uint8_t *data = mmap(NULL, tamanho_arquivo, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (data == MAP_FAILED)
    {
        perror("Erro no mmap de escrita");
        close(fd);
        free(ord);
        return;
    }

    memcpy(data, &mem->tamanho_mem, sizeof(uint32_t));
    size_t offset = sizeof(uint32_t);
    for (int i = 0; i < count; i++)
    {
        Bloco *b = ord[i];
        Header h;
        h.end = b->end;
        h.id = b->id;
        h.tamanho_total = b->tamanho_total;
        h.tamanho_conteudo = b->tamanho_conteudo;

        memcpy(data + offset, &h, sizeof(Header));
        if (b->conteudo != NULL && b->tamanho_conteudo > 0)
        {
            memcpy(data + offset + sizeof(Header), b->conteudo, b->tamanho_conteudo);
        }

        offset += b->tamanho_conteudo + sizeof(Header);
    }

    munmap(data, tamanho_arquivo);
    close(fd);
    free(ord);
}

typedef struct
{
    Bloco **bl;
    uint8_t **src;
    int inicio;
    int fim;
} CopiaArgs;

void *copia_thread(void *arg)
{
    CopiaArgs *a = (CopiaArgs *)arg;
    for (int i = a->inicio; i < a->fim; i++)
    {
        if (a->bl[i]->tamanho_conteudo > 0)
            memcpy(a->bl[i]->conteudo, a->src[i], a->bl[i]->tamanho_conteudo);
    }
    return NULL;
}

void copiar_paralelo(Bloco **bl, uint8_t **src, int n, int threads)
{
    int num_threads = threads;
    if (num_threads <= 0)
    {
        num_threads = get_nprocs();
        if (num_threads < 1)
            num_threads = 1;
        int util = n / 4096;
        if (util < 1)
            util = 1;
        if (num_threads > util)
            num_threads = util;
    }

    pthread_t *th = (pthread_t *)malloc(sizeof(pthread_t) * num_threads);
    CopiaArgs *args = (CopiaArgs *)malloc(sizeof(CopiaArgs) * num_threads);
    char *criada = (char *)calloc(num_threads, 1);

    for (int t = 0; t < num_threads; t++)
    {
        args[t].bl = bl;
        args[t].src = src;
        args[t].inicio = (int)(((int64_t)n * t) / num_threads);
        args[t].fim = (int)(((int64_t)n * (t + 1)) / num_threads);
        criada[t] = (pthread_create(&th[t], NULL, copia_thread, &args[t]) == 0);
        if (!criada[t])
            copia_thread(&args[t]); 
    }
    for (int t = 0; t < num_threads; t++)
        if (criada[t])
            pthread_join(th[t], NULL);

    free(th);
    free(args);
    free(criada);
}

void carregar_img(char *arq, Memoria *mem, int threads)
{

    int fd = open(arq, O_RDONLY);
    if (fd == -1)
    {
        perror("Erro ao abrir arquivo de imagem");
        exit(1);
    }
    struct stat sb;
    fstat(fd, &sb);
    size_t tamanho_arquivo = sb.st_size;
    uint8_t *data = mmap(NULL, tamanho_arquivo, PROT_READ, MAP_PRIVATE, fd, 0);
    memcpy(&mem->tamanho_mem, data, 4); // primeiro ponteiro

    uint32_t maior_id = 0;
    for (size_t o = sizeof(uint32_t); o + sizeof(Header) <= tamanho_arquivo;)
    {
        Header hh;
        memcpy(&hh, data + o, sizeof(Header));
        if (hh.tamanho_total == 0)
            break;
        if (hh.id > maior_id)
            maior_id = hh.id;
        o += sizeof(Header) + hh.tamanho_conteudo;
    }
    mem->max_blocos = (int)maior_id;
    inicializar_memoria(mem);
    Bloco **bl = (Bloco **)malloc(sizeof(Bloco *) * mem->max_blocos);
    uint8_t **src = (uint8_t **)malloc(sizeof(uint8_t *) * mem->max_blocos);
    int n_copias = 0;
    size_t offset = sizeof(uint32_t);

    uint32_t endereco_esperado = 0;

    while (offset < tamanho_arquivo)
    {
        Header hdr;
        memcpy(&hdr, data + offset, sizeof(Header));
        Header *h = &hdr;
        if (h->tamanho_total == 0)
        {
            break;
        }
        if (h->end > endereco_esperado)
        {
            uint32_t tam_livre = h->end - endereco_esperado;

            BlocoLivre *livre = (BlocoLivre *)malloc(sizeof(BlocoLivre));
            livre->end = endereco_esperado;
            livre->tamanho = tam_livre;
            livre->prox = NULL;
            livre->ant = NULL;

            inserir_bloco_livre_ordenado(mem, livre);
        }

        Bloco *b = malloc(sizeof(Bloco));
        b->end = h->end;
        b->id = h->id;
        b->tamanho_total = h->tamanho_total;
        b->tamanho_conteudo = h->tamanho_conteudo;
        b->conteudo = malloc(b->tamanho_conteudo);

        mem->vec_blocos[b->id] = b;

        bl[n_copias] = b;
        src[n_copias] = data + offset + sizeof(Header);
        n_copias++;
        mem->mem_livre -= b->tamanho_total;
        endereco_esperado = h->end + h->tamanho_total;
        offset += sizeof(Header) + h->tamanho_conteudo;
        mem->n_blocos++;
    }

    if (endereco_esperado < mem->tamanho_mem)
    {
        uint32_t tam_livre_final = mem->tamanho_mem - endereco_esperado;

        BlocoLivre *livre_final = (BlocoLivre *)malloc(sizeof(BlocoLivre));
        livre_final->end = endereco_esperado;
        livre_final->tamanho = tam_livre_final;
        livre_final->prox = NULL;
        livre_final->ant = NULL;

        inserir_bloco_livre_ordenado(mem, livre_final);
    }

    copiar_paralelo(bl, src, n_copias, threads);
    free(bl);
    free(src);

    munmap(data, tamanho_arquivo);
    close(fd);
}

Memoria *defrag(Memoria *mem, int n_blocos, int num_threads)
{
    (void)n_blocos;
    (void)num_threads;
    if (mem == NULL)
        return mem;

    int n = 0;
    Bloco **ord = obter_blocos_ordenados(mem, &n);
    uint32_t pos = 0;
    for (int i = 0; i < n; i++)
    {
        ord[i]->end = pos;
        pos += ord[i]->tamanho_total;
    }
    free(ord);

    BlocoLivre *curr = mem->inicio_livres;
    while (curr != NULL)
    {
        BlocoLivre *temp = curr;
        curr = curr->prox;
        free(temp);
    }
    mem->inicio_livres = NULL;

    if (pos < mem->tamanho_mem)
    {
        BlocoLivre *livre_unico = (BlocoLivre *)malloc(sizeof(BlocoLivre));
        livre_unico->end = pos;
        livre_unico->tamanho = mem->tamanho_mem - pos;
        livre_unico->prox = NULL;
        livre_unico->ant = NULL;
        mem->inicio_livres = livre_unico;
    }
    return mem;
}

static BlocoLivre *buscar_livre(Memoria *mem, uint32_t tam)
{
    BlocoLivre *b = mem->inicio_livres;
    while (b != NULL && b->tamanho < tam)
        b = b->prox;
    return b;
}

void insert_dump(char *arq, Memoria *mem, int threads)
{
    int fd = open(arq, O_RDONLY);
    if (fd == -1)
    {
        return;
    }

    struct stat sb;
    fstat(fd, &sb);
    size_t tam_arq = (size_t)sb.st_size;
    if (tam_arq < 8)
    {
        close(fd);
        return;
    }
    uint8_t *data = mmap(NULL, tam_arq, PROT_READ, MAP_PRIVATE, fd, 0);
    if (data == MAP_FAILED)
    {
        close(fd);
        return;
    }

    uint32_t tamanho_total, tamanho_conteudo;
    memcpy(&tamanho_total, data, 4);
    memcpy(&tamanho_conteudo, data + 4, 4);
    if (tamanho_conteudo > tam_arq - 8)
        tamanho_conteudo = (uint32_t)(tam_arq - 8);
    if (tamanho_conteudo > tamanho_total)
        tamanho_conteudo = tamanho_total;

    if (tamanho_total == 0 || mem->mem_livre < tamanho_total)
    {
        munmap(data, tam_arq);
        close(fd);
        return;
    }
    int novo_id = encontrar_menor_id_livre(mem);
    if (novo_id == -1)
    {
        munmap(data, tam_arq);
        close(fd);
        return;
    }

    BlocoLivre *b = buscar_livre(mem, tamanho_total);

    if (b == NULL)
    {
        defrag(mem, mem->n_blocos, threads);
        b = buscar_livre(mem, tamanho_total);
    }
    if (b == NULL)
    {
        munmap(data, tam_arq);
        close(fd);
        return;
    }

    Bloco *novo = (Bloco *)malloc(sizeof(Bloco));
    novo->id = novo_id;
    novo->end = b->end;
    novo->tamanho_total = tamanho_total;
    novo->tamanho_conteudo = tamanho_conteudo;
    novo->conteudo = (uint8_t *)malloc(tamanho_conteudo);

    memcpy(novo->conteudo, data + 8, tamanho_conteudo);

    munmap(data, tam_arq);
    close(fd);

    mem->vec_blocos[novo_id] = novo;
    mem->mem_livre -= tamanho_total;
    mem->n_blocos++;

    desligar_livre(mem, b);
    if (b->tamanho == tamanho_total)
    {
        free(b);
    }
    else
    {
        b->end += tamanho_total;
        b->tamanho -= tamanho_total;
        b->prox = NULL;
        b->ant = NULL;

        inserir_bloco_livre_ordenado(mem, b);
    }
}

int remove_bloco(int id, Memoria *mem)
{
    if (id <= 0 || id >= mem->max_blocos)
        return 0;
    if (mem->vec_blocos[id])
    {
        Bloco *b = mem->vec_blocos[id];
        mem->mem_livre += b->tamanho_total;

        uint32_t ini = b->end;
        uint32_t tam = b->tamanho_total;
        BlocoLivre *l = mem->inicio_livres;
        while (l != NULL)
        {
            BlocoLivre *prox = l->prox;
            if (l->end + l->tamanho == b->end)
            {
                ini = l->end;
                tam += l->tamanho;
                desligar_livre(mem, l);
                free(l);
            }
            else if (l->end == b->end + b->tamanho_total)
            {
                tam += l->tamanho;
                desligar_livre(mem, l);
                free(l);
            }
            l = prox;
        }

        BlocoLivre *novo = (BlocoLivre *)malloc(sizeof(BlocoLivre));
        novo->end = ini;
        novo->tamanho = tam;
        novo->prox = NULL;
        novo->ant = NULL;

        inserir_bloco_livre_ordenado(mem, novo);
        if (b->conteudo != NULL)
        {
            free(b->conteudo);
        }
        free(b);
        mem->vec_blocos[id] = NULL;
    }
    return 0;
}

void exec_input(int id, unsigned int offset, char *text, Memoria *mem)
{
    if (!text || id <= 0 || id >= mem->max_blocos || !mem->vec_blocos[id])
    {
        return;
    }
    Bloco *b = mem->vec_blocos[id];
    size_t len = strlen(text);
    if (len == 0 || (uint64_t)offset + len > b->tamanho_total)
    {
        return;
    }

    uint32_t fim = offset + (uint32_t)len;
    if (fim > b->tamanho_conteudo)
    {
        uint8_t *novo_ptr = realloc(b->conteudo, fim);
        if (!novo_ptr)
            return;
        if (offset > b->tamanho_conteudo)
            memset(novo_ptr + b->tamanho_conteudo, 0, offset - b->tamanho_conteudo);
        b->conteudo = novo_ptr;
        b->tamanho_conteudo = fim;
    }
    memcpy(b->conteudo + offset, text, len);
}

void executar_cmds(FILE *comandos, Memoria *mem, int threads)
{
    char line[LINE_BUFFER];
    while (fgets(line, LINE_BUFFER, comandos) != NULL)
    {
        char cmd[32];

        if (sscanf(line, "%31s", cmd) != 1)
            continue;

        if (strcmp(cmd, "INSERT") == 0)
        {
            char filename[256];
            if (sscanf(line, "INSERT %255s", filename) == 1)
            {
                insert_dump(filename, mem, threads);
            }
        }
        else if (strcmp(cmd, "DEFRAG") == 0)
        {
            defrag(mem, mem->n_blocos, threads);
        }
        else if (strcmp(cmd, "REMOVE") == 0)
        {
            int id;
            if (sscanf(line, "REMOVE %d", &id) == 1)
            {
                remove_bloco(id, mem);
            }
        }
        else if (strcmp(cmd, "INPUT") == 0)
        {
            int id;
            unsigned int hex_val;
            int offset = 0;
            if (sscanf(line, "INPUT %d %i%n", &id, &hex_val, &offset) == 2)
            {
                char *texto = line + offset;
                if (*texto == ' ')
                    texto++;
                texto[strcspn(texto, "\r\n")] = '\0';
                exec_input(id, hex_val, texto, mem);
            }
        }
    }
}

int main(int argv, char **argc)
{

    if (argv != 5)
    {
        printf("Usage: ./eachunks9797041 <comandos> <imagem> <saída> <threads>\n");
        return -1;
    }
    char *cfile = argc[1];
    char *ifile = argc[2];
    char *sfile = argc[3];
    int threads = atoi(argc[4]);
    Memoria *mem = (Memoria *)malloc(sizeof(Memoria));

    carregar_img(ifile, mem, threads);

    FILE *comandos = fopen(cfile, "r");
    if (!comandos)
    {
        perror("Erro ao abrir arquivo de comandos");
        return 1;
    }
#ifdef DEBUG
    print_stats(mem);
    printf("\n ---------------- depois dos comandos ---------------- \n");
#endif
    executar_cmds(comandos, mem, threads);
    fclose(comandos);
#ifdef DEBUG
    print_stats(mem);
#endif

    salvar_img(sfile, mem);

    return 0;
}