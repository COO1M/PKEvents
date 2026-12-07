using System.Buffers.Binary;
using PKHeX.Core;

static partial class Program
{
    private sealed record Encounter(ushort Species, int Form, string Name, string English, int Stars, string Region);

    private static int EventEdition(string game) => game switch
    {
        "scarlet" => 1,
        "violet" => 2,
        _ => throw new InvalidDataException("未知的游戏版本。"),
    };

    private static object DescribeEvent(string kind, string folder, string game, int revision)
    {
        int edition = EventEdition(game);
        return kind switch
        {
            "raid" => DescribeRaid(folder, revision, edition),
            "outbreak" when revision > 0 => DescribeOutbreak(folder, revision, edition),
            _ => throw new InvalidDataException("此版本不支持该活动类型。"),
        };
    }

    private static object PreviewRaid(string path, string game) => new
    {
        encounters = VerifyEncounters(RaidEncounters(ReadEventFile(path, Raid[1].Size), EventEdition(game))),
    };

    private static object DescribeRaid(string folder, int revision, int edition)
    {
        byte[][] tables = Raid.Skip(1).Select(file => ReadSummaryTable(folder, "raid", file, revision)).ToArray();
        var priority = EventTable.Entries(tables[3]);
        int identifier = priority.FirstOrDefault()?.Int32(0) ?? 0;
        if (identifier <= 0)
            throw new InvalidDataException("团体战活动缺少有效的配信标识。");
        if (FindFile(folder, "raid", Raid[0].Name, false, revision) is { } idPath
            && BinaryPrimitives.ReadInt32LittleEndian(ReadEventFile(idPath, Raid[0].Size)) != identifier)
            throw new InvalidDataException("团体战活动标识与配信内容不一致。");

        return new { identifier, encounters = VerifyEncounters(RaidEncounters(tables[0], edition)) };
    }

    private static Encounter[] RaidEncounters(byte[] table, int edition)
    {
        var encounters = new List<Encounter>();
        foreach (var row in EventTable.Entries(table))
        {
            var info = row.Child(0) ?? throw new InvalidDataException("团体战条目缺少配置。");
            var boss = info.Child(9) ?? throw new InvalidDataException("团体战条目缺少宝可梦。");
            ushort species = boss.UInt16(0);
            short version = info.Int16(0);
            if (species == 0 || (version != 0 && version != edition))
                continue;
            int stars = info.Int32(3);
            if (stars is < 1 or > 7)
                throw new InvalidDataException("团体战条目的星级无效。");
            encounters.Add(NameEncounter(species, boss.Int16(1), stars, ""));
        }
        return encounters.Distinct().ToArray();
    }

    private static object DescribeOutbreak(string folder, int revision, int edition)
    {
        int count = revision >= 2 && FindFile(folder, "outbreak", Outbreak[^1].Name, false, revision) is not null
            ? Outbreak.Length : Outbreak.Length - 1;
        var tables = Outbreak.Take(count).Select(file => ReadSummaryTable(folder, "outbreak", file, revision)).ToArray();
        return new { encounters = VerifyEncounters(OutbreakEncounters(tables, edition)) };
    }

    private static Encounter[] OutbreakEncounters(byte[]?[] tables, int edition)
    {
        var pokemon = new Dictionary<ulong, EventTable>();
        var entries = tables[0] is { } pokedata ? EventTable.Entries(pokedata) : [];
        foreach (var row in entries)
        {
            ulong id = row.UInt64(0);
            if (id != 0 && row.UInt16(1) != 0 && !pokemon.TryAdd(id, row))
                throw new InvalidDataException("大量出现配信包含重复的宝可梦编号。");
        }
        var encounters = new List<Encounter>();
        string[] regions = ["帕底亚", "北上乡", "蓝莓学园"];
        for (int region = 0; region + 1 < tables.Length; region++)
        {
            if (tables[region + 1] is not { } zoneTable)
                continue;
            foreach (var zone in EventTable.Entries(zoneTable))
            {
                if (zone.UInt64(0) == 0)
                    continue;
                for (int field = 2; field <= 10; field += 2)
                {
                    ulong id = zone.UInt64(field);
                    if (id == 0 || zone.Int16(field + 1) <= 0)
                        continue;
                    if (!pokemon.TryGetValue(id, out var entry))
                        throw new InvalidDataException("大量出现区域引用了不存在的宝可梦。");
                    if (entry.Child(9) is { } versions && (versions.Byte(0) != 0 || versions.Byte(1) != 0)
                        && versions.Byte(edition - 1) == 0)
                        continue;
                    encounters.Add(NameEncounter(entry.UInt16(1), entry.Byte(3), 0, regions[region]));
                }
            }
        }
        return encounters.Distinct().ToArray();
    }

    private static object InspectActivities(SAV9SV save)
    {
        string game = Edition(save);
        int edition = EventEdition(game);
        var blocks = save.AllBlocks.ToDictionary(block => block.Key);
        var raid = ReadSavedEncounters(() => ReadSavedRaid(blocks, edition));
        var outbreak = ReadSavedEncounters(() => save.SaveRevision == 0 ? [] : OutbreakEncounters(
            Outbreak.Take(save.SaveRevision >= 2 ? Outbreak.Length : Outbreak.Length - 1)
                .Select(file => ReadSavedBlock(blocks, file)).ToArray(), edition));
        return new { game, revision = save.SaveRevision, activities = new { raid, outbreak } };
    }

    private static Encounter[] ReadSavedRaid(IReadOnlyDictionary<uint, SCBlock> blocks, int edition)
    {
        var identifier = ReadSavedBlock(blocks, Raid[0]);
        if (identifier is null || BinaryPrimitives.ReadInt32LittleEndian(identifier) == 0)
            return [];
        var table = ReadSavedBlock(blocks, Raid[1])
            ?? throw new InvalidDataException("存档缺少团体战登场数据。");
        return RaidEncounters(table, edition);
    }

    private static byte[]? ReadSavedBlock(IReadOnlyDictionary<uint, SCBlock> blocks, BlockFile file)
    {
        if (!blocks.TryGetValue(file.Key, out var block) || block.Type == SCTypeCode.None)
            return null;
        var data = block.Data;
        if (block.Type != SCTypeCode.Object || data.Length != file.Size)
            throw new InvalidDataException($"存档中的 {file.Name} 区块无效。");
        if (data.IndexOfAnyExcept((byte)0) < 0)
            return null;
        if (file.Size != sizeof(uint) && !HasEventTable(data))
            throw new InvalidDataException($"存档中的 {file.Name} 表结构无效。");
        return data.ToArray();
    }

    private static Encounter[]? ReadSavedEncounters(Func<Encounter[]> read)
    {
        try
        {
            return read();
        }
        catch (Exception error) when (error is InvalidDataException or ArgumentOutOfRangeException
            or IndexOutOfRangeException or OverflowException)
        {
            return null;
        }
    }

    private static byte[] ReadSummaryTable(string folder, string kind, BlockFile file, int revision)
    {
        string path = FindFile(folder, kind, file.Name, false, revision)
            ?? throw new InvalidDataException($"活动包缺少 {file.Name}。");
        return ReadEventFile(path, file.Size);
    }

    private static Encounter NameEncounter(ushort internalSpecies, int form, int stars, string region)
    {
        ushort species = SpeciesConverter.GetNational9(internalSpecies);
        var strings = GameInfo.GetStrings("zh-Hans");
        var names = strings.specieslist;
        var english = GameInfo.GetStrings("en").specieslist;
        if (species == 0 || species >= names.Length || species >= english.Length || form < 0)
            throw new InvalidDataException("活动配信中有未知的宝可梦。");
        string name = names[species];
        if (form is > 0 and <= byte.MaxValue)
        {
            string formName = FormConverter.GetStringFromForm(species, (byte)form, strings, EntityContext.Gen9);
            if (!string.IsNullOrWhiteSpace(formName))
                name += $"（{formName}）";
        }
        return new Encounter(species, form, name, english[species], stars, region);
    }

    private static Encounter[] VerifyEncounters(Encounter[] encounters)
    {
        if (encounters.Length == 0)
            throw new InvalidDataException("当前游戏的配信没有登场内容。");
        return encounters;
    }

    // Slot order follows the public pkNX SV Raid and World FlatBuffers schemas.
    private sealed class EventTable
    {
        private readonly byte[] data;
        private readonly int position;
        private readonly int layout;
        private readonly int layoutSize;
        private readonly int tableSize;

        private EventTable(byte[] data, int position)
        {
            this.data = data;
            this.position = position;
            layout = checked(position - BinaryPrimitives.ReadInt32LittleEndian(data.AsSpan(position, 4)));
            layoutSize = BinaryPrimitives.ReadUInt16LittleEndian(data.AsSpan(layout, 2));
            tableSize = BinaryPrimitives.ReadUInt16LittleEndian(data.AsSpan(checked(layout + 2), 2));
            if (layoutSize < 4 || layoutSize % 2 != 0 || layoutSize > data.Length - layout
                || tableSize < 4 || tableSize > data.Length - position)
                throw new InvalidDataException("活动配信表布局无效。");
        }

        private ReadOnlySpan<byte> Field(int slot, int size)
        {
            int address = 4 + slot * 2;
            if (address >= layoutSize)
                return default;
            int offset = BinaryPrimitives.ReadUInt16LittleEndian(data.AsSpan(layout + address, 2));
            if (offset == 0)
                return default;
            if (offset < 4 || offset > tableSize - size)
                throw new InvalidDataException("活动配信字段越界。");
            return data.AsSpan(position + offset, size);
        }

        public byte Byte(int slot) => Field(slot, 1) is { IsEmpty: false } value ? value[0] : (byte)0;
        public short Int16(int slot) => (short)UInt16(slot);
        public ushort UInt16(int slot) => Field(slot, 2) is { IsEmpty: false } value ? BinaryPrimitives.ReadUInt16LittleEndian(value) : (ushort)0;
        public int Int32(int slot) => Field(slot, 4) is { IsEmpty: false } value ? BinaryPrimitives.ReadInt32LittleEndian(value) : 0;
        public ulong UInt64(int slot) => Field(slot, 8) is { IsEmpty: false } value ? BinaryPrimitives.ReadUInt64LittleEndian(value) : 0;

        private int Offset(int slot)
        {
            var value = Field(slot, 4);
            if (value.IsEmpty)
                return 0;
            int field = BinaryPrimitives.ReadUInt16LittleEndian(data.AsSpan(layout + 4 + slot * 2, 2));
            return Target(data, position + field);
        }

        private static int Target(byte[] data, int origin)
        {
            int offset = BinaryPrimitives.ReadInt32LittleEndian(data.AsSpan(origin, 4));
            if (offset < 4 || offset > data.Length - origin - 4)
                throw new InvalidDataException("活动配信指针越界。");
            return origin + offset;
        }

        public EventTable? Child(int slot) => Offset(slot) is int target && target != 0 ? new(data, target) : null;

        public static EventTable[] Entries(byte[] data)
        {
            var root = new EventTable(data, Target(data, 0));
            int vector = root.Offset(0);
            if (vector == 0)
                throw new InvalidDataException("活动配信缺少条目表。");
            int count = BinaryPrimitives.ReadInt32LittleEndian(data.AsSpan(vector, 4));
            if (count < 0 || count > (data.Length - vector - 4) / 4)
                throw new InvalidDataException("活动配信条目数量无效。");
            var entries = new EventTable[count];
            for (int i = 0; i < count; i++)
                entries[i] = new EventTable(data, Target(data, vector + 4 + 4 * i));
            return entries;
        }
    }
}
