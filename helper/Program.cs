using System.Buffers.Binary;
using System.Text;
using System.Text.Json;
using PKHeX.Core;

static partial class Program
{
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);
    private const ushort PechaBerry = 2550;
    private const uint OutbreakEnabled = 0x61552076;
    private static readonly InventoryType[] Pockets =
    [
        InventoryType.Medicine, InventoryType.Balls, InventoryType.BattleItems,
        InventoryType.Berries, InventoryType.Items, InventoryType.TMHMs,
        InventoryType.Treasure, InventoryType.Ingredients, InventoryType.KeyItems,
        InventoryType.Candy,
    ];
    private static readonly BlockFile[] Raid =
    [
        new(0x37B99B4D, "event_raid_identifier", 4),
        new(0x0520A1B0, "raid_enemy_array", 30000),
        new(0x7D6C2B82, "fixed_reward_item_array", 27456),
        new(0xA52B4811, "lottery_reward_item_array", 53464),
        new(0x095451E4, "raid_priority_array", 88),
    ];
    private static readonly BlockFile[] Outbreak =
    [
        new(0x6C1A131B, "pokedata_array", 3608),
        new(0x3FDC5DFF, "zone_main_array", 768),
        new(0xF9F156A3, "zone_su1_array", 768),
        new(0x1B45E41C, "zone_su2_array", 768),
    ];

    private static int Main(string[] args)
    {
        Console.OutputEncoding = new UTF8Encoding(false);
        if (args is ["serve"])
            return Serve();

        var response = Execute(args);
        Console.WriteLine(JsonSerializer.Serialize(response, Json));
        return response.Ok ? 0 : 1;
    }

    private static int Serve()
    {
        Console.InputEncoding = new UTF8Encoding(false, true);
        var workers = new List<Task>(3);
        object output = new();
        try
        {
            while (Console.ReadLine() is { } line)
            {
                var request = JsonSerializer.Deserialize<EditorRequest>(line, Json);
                if (request is null || request.Args is null)
                    return 2;

                workers.Add(Task.Run(() =>
                {
                    var response = Execute(request.Args);
                    var reply = new { request.Id, response.Ok, response.Result, response.Error };
                    var message = JsonSerializer.Serialize(reply, Json);
                    lock (output)
                    {
                        Console.WriteLine(message);
                        Console.Out.Flush();
                    }
                }));
                if (workers.Count == 3)
                {
                    var done = Task.WhenAny(workers).GetAwaiter().GetResult();
                    done.GetAwaiter().GetResult();
                    workers.Remove(done);
                }
            }
            Task.WhenAll(workers).GetAwaiter().GetResult();
            return 0;
        }
        catch (Exception error) when (error is IOException or JsonException or DecoderFallbackException)
        {
            return 2;
        }
    }

    private static EditorResponse Execute(string[] args)
    {
        try
        {
            object result = args switch
            {
                ["inspect", var path] => Inspect(ReadSave(path)),
                ["inspect-activities", var path] => InspectActivities(ReadSave(path)),
                ["inventory", var path] => Inventory(ReadSave(path)),
                ["items", var path, var edits, var output] => EditItems(path, edits, output),
                ["event", var path, var kind, var files, var output] => EditEvent(path, kind, files, output, false),
                ["event-summary", var kind, var files, var game, var revision] => DescribeEvent(kind, files, game, int.Parse(revision)),
                ["raid-preview", var file, var game] => PreviewRaid(file, game),
                ["clear", var path, var kind, var files, var output] => EditEvent(path, kind, files, output, true),
                _ => throw new ArgumentException("Invalid helper command."),
            };
            return new(true, result, null);
        }
        catch (Exception error)
        {
            return new(false, null, error.Message);
        }
    }

    private sealed record EditorRequest(long Id, string[] Args);
    private sealed record EditorResponse(bool Ok, object? Result, string? Error);

    private static SAV9SV ReadSave(string path)
    {
        if (new FileInfo(path).Length is < 100000 or > 32000000)
            throw new InvalidDataException("存档大小不符合 Pokemon Scarlet 或 Pokemon Violet 的 main。");
        byte[] bytes = File.ReadAllBytes(path);
        if (!SwishCrypto.GetIsHashValid(bytes))
            throw new InvalidDataException("无法读取存档，main 的完整性检查失败。");
        var save = new SAV9SV(bytes);
        _ = Edition(save);
        return save;
    }

    private static string Edition(SAV9SV save) => save.Version switch
    {
        GameVersion.SL => "scarlet",
        GameVersion.VL => "violet",
        _ => throw new InvalidDataException("这个 main 不属于 Pokemon Scarlet 或 Pokemon Violet。"),
    };

    private static object Inspect(SAV9SV save) => new { game = Edition(save), revision = save.SaveRevision };

    private static object Inventory(SAV9SV save)
    {
        var storage = ItemStorage9SV.Instance;
        var bag = new PlayerBag9(save);
        var names = GameInfo.GetStrings("zh-Hans").itemlist;
        var english = GameInfo.GetStrings("en").itemlist;
        var items = new List<ItemInfo>();
        foreach (var pouch in Pockets)
        {
            foreach (ushort id in storage.GetItems(pouch))
            {
                uint count = save.Items.GetItemQuantity(id);
                bool editable = pouch != InventoryType.KeyItems && storage.IsLegal(pouch, id, 1);
                bool addOnly = id == PechaBerry;
                if (count == 0 && !editable && !addOnly)
                    continue;
                items.Add(new(id, names[id], english[id], pouch.ToString(), count,
                    bag.GetMaxCount(pouch, id), editable, addOnly));
            }
        }
        return items;
    }

    private static object EditItems(string path, string edits, string output)
    {
        var before = ReadSave(path);
        var after = ReadSave(path);
        var storage = ItemStorage9SV.Instance;
        var bag = new PlayerBag9(after);
        var changes = JsonSerializer.Deserialize<ItemEdit[]>(File.ReadAllText(edits), Json)
            ?? throw new InvalidDataException("没有背包修改。");
        if (changes.Length == 0 || changes.Select(x => x.Id).Distinct().Count() != changes.Length)
            throw new InvalidDataException("背包修改为空或含重复条目。");

        foreach (var change in changes)
        {
            var type = ItemStorage9SV.GetInventoryPouch(change.Id);
            if (type == InventoryType.None || !storage.IsLegal(type, change.Id, 1)
                || (type == InventoryType.KeyItems && (change.Id != PechaBerry || change.Count != 1)))
                throw new InvalidDataException("该道具当前不可编辑。");
            if (change.Count is null)
            {
                after.Items.DeleteItem(change.Id);
                continue;
            }
            if (change.Count < 1 || change.Count > bag.GetMaxCount(type, change.Id))
                throw new InvalidDataException("道具数量超过允许范围。");
            if (change.Id == PechaBerry && after.Items.GetItemQuantity(PechaBerry) != 0)
                continue;
            after.Items.SetItemQuantity(change.Id, change.Count.Value);
        }

        // Restrict output to the one block used by the targeted inventory editor.
        var changed = before.AllBlocks.Zip(after.AllBlocks).Where(x => !Equal(x.First, x.Second)).ToArray();
        if (changed.Length > 1)
            throw new InvalidDataException("背包修改影响了其他存档区块。");
        var result = WriteAndRead(output, before, after.AllBlocks);
        foreach (var change in changes)
        {
            uint expected = change.Id == PechaBerry
                ? Math.Max(1u, before.Items.GetItemQuantity(PechaBerry))
                : (uint)(change.Count ?? 0);
            if (result.Items.GetItemQuantity(change.Id) != expected)
                throw new InvalidDataException("写入的道具数量与预期不符。");
        }
        return new { changed = changed.Length != 0 };
    }

    private static object EditEvent(string path, string kind, string folder, string output, bool clear)
    {
        var save = ReadSave(path);
        var blocks = new SortedDictionary<uint, SCBlock>(save.AllBlocks.ToDictionary(x => x.Key));
        BlockFile[] files = kind switch
        {
            "raid" => Raid,
            "outbreak" => Outbreak,
            _ => throw new ArgumentException("未知的活动类型。"),
        };
        if (kind == "outbreak" && save.SaveRevision == 0)
            throw new InvalidDataException("此存档尚不支持大量出现活动。请先用游戏更新版载入并保存。");

        foreach (var file in files)
        {
            bool blueberry = file == Outbreak[^1];
            if (blueberry && save.SaveRevision < 2)
                continue;
            string? source = FindFile(folder, kind, file.Name, clear, save.SaveRevision);
            if (source is null && blueberry && !clear)
                source = FindFile(Path.Combine(folder, "null-base"), kind, file.Name, true, save.SaveRevision);
            if (source is null)
                throw new InvalidDataException($"活动包缺少 {file.Name}。");
            byte[] data = ReadEventFile(source, file.Size);
            if (blocks.TryGetValue(file.Key, out var previous)
                && previous.Type is not (SCTypeCode.Object or SCTypeCode.None))
                throw new InvalidDataException($"无法识别 {file.Name} 对应的存档区块。");
            blocks[file.Key] = MakeBlock(file.Key, SCTypeCode.Object, data);
        }

        if (kind == "outbreak")
        {
            if (!blocks.TryGetValue(OutbreakEnabled, out var enabled)
                || enabled.Type is not (SCTypeCode.Bool1 or SCTypeCode.Bool2 or SCTypeCode.None))
                throw new InvalidDataException("存档缺少有效的大量出现开关。");
            blocks[OutbreakEnabled] = MakeBlock(OutbreakEnabled, SCTypeCode.Bool2, []);
        }
        bool changed = !SameBlocks(save.AllBlocks, blocks.Values);
        WriteAndRead(output, save, blocks.Values.ToArray());
        return new { changed };
    }

    private static string? FindFile(string folder, string kind, string name, bool clear, int revision)
    {
        string[] suffixes = kind == "raid"
            ? clear ? [""] : revision switch
            {
                0 => ["_1_3_0", ""],
                1 => ["_2_0_0", "_1_3_0", ""],
                _ => ["_3_0_0", "_2_0_0", "_1_3_0", ""],
            }
            : revision == 1 ? ["_2_0_0"] : ["_3_0_0", "_2_0_0"];
        return suffixes.Select(suffix => Path.Combine(folder, name + suffix)).FirstOrDefault(File.Exists);
    }

    private static byte[] ReadEventFile(string path, int size)
    {
        if (new FileInfo(path).Length != size)
            throw new InvalidDataException($"活动文件大小不正确：{Path.GetFileName(path)}。");
        byte[] bytes = File.ReadAllBytes(path);
        if (size != sizeof(uint) && !HasEventTable(bytes))
            throw new InvalidDataException($"活动文件结构无效：{Path.GetFileName(path)}。");
        return bytes;
    }

    private static bool HasEventTable(ReadOnlySpan<byte> bytes)
    {
        // Event tables have a root FlatBuffer table whose first field is an offset vector.
        int root = BinaryPrimitives.ReadInt32LittleEndian(bytes);
        if (root < 4 || root > bytes.Length - 4)
            return false;
        long layout = (long)root - BinaryPrimitives.ReadInt32LittleEndian(bytes[root..]);
        if (layout < 4 || layout > bytes.Length - 6)
            return false;
        var table = bytes[(int)layout..];
        int tableSize = BinaryPrimitives.ReadUInt16LittleEndian(table);
        int objectSize = BinaryPrimitives.ReadUInt16LittleEndian(table[2..]);
        int field = BinaryPrimitives.ReadUInt16LittleEndian(table[4..]);
        if (tableSize < 6 || tableSize > table.Length || objectSize > bytes.Length - root
            || field < 4 || field > objectSize - 4)
            return false;
        int position = root + field;
        int offset = BinaryPrimitives.ReadInt32LittleEndian(bytes[position..]);
        if (offset < 4 || offset > bytes.Length - position - 4)
            return false;
        int vector = position + offset;
        int count = BinaryPrimitives.ReadInt32LittleEndian(bytes[vector..]);
        return count >= 0 && count <= (bytes.Length - vector - 4) / 4;
    }

    // The library's constructors are internal. Read a normal serialized block using its public reader.
    private static SCBlock MakeBlock(uint key, SCTypeCode type, ReadOnlySpan<byte> data)
    {
        var stream = new SCXorShift32(key);
        bool isObject = type == SCTypeCode.Object;
        var bytes = new byte[1 + (isObject ? 4 + data.Length : 0)];
        bytes[0] = (byte)((byte)type ^ stream.Next());
        if (isObject)
        {
            BinaryPrimitives.WriteInt32LittleEndian(bytes.AsSpan(1), data.Length ^ stream.Next32());
            for (int i = 0; i < data.Length; i++)
                bytes[i + 5] = (byte)(data[i] ^ stream.Next());
        }
        int position = 0;
        return SCBlock.ReadFromOffset(bytes, key, ref position);
    }

    private static SAV9SV WriteAndRead(string output, SAV9SV before, IReadOnlyList<SCBlock> expected)
    {
        using (var file = new FileStream(output, FileMode.CreateNew))
            file.Write(SwishCrypto.Encrypt(expected));
        var candidate = ReadSave(output);
        if (Edition(candidate) != Edition(before) || !SameBlocks(candidate.AllBlocks, expected))
            throw new InvalidDataException("生成的存档未通过重新读取校验。");
        return candidate;
    }

    private static bool SameBlocks(IEnumerable<SCBlock> left, IEnumerable<SCBlock> right)
        => left.SequenceEqual(right, new BlockComparer());

    private static bool Equal(SCBlock left, SCBlock right)
        => left.Key == right.Key && left.Type == right.Type && left.SubType == right.SubType
            && left.Data.SequenceEqual(right.Data);

    private sealed class BlockComparer : IEqualityComparer<SCBlock>
    {
        public bool Equals(SCBlock? left, SCBlock? right) => left is not null && right is not null && Equal(left, right);
        public int GetHashCode(SCBlock block) => (int)block.Key;
    }
    private sealed record ItemInfo(ushort Id, string Name, string English, string Pouch, uint Count,
        int Max, bool Editable, bool AddOnly);
    private sealed record ItemEdit(ushort Id, int? Count);
    private sealed record BlockFile(uint Key, string Name, int Size);
}
