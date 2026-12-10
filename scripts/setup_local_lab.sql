-- Script idempotente para crear el laboratorio local en MDGOTINT64335\INSTANCIALOCAL
SET NOCOUNT ON;

IF DB_ID(N'DbFondos_Lab_PRD') IS NULL
BEGIN
    CREATE DATABASE [DbFondos_Lab_PRD];
    PRINT 'Base de datos DbFondos_Lab_PRD creada.';
END
ELSE
    PRINT 'Base de datos DbFondos_Lab_PRD ya existe.';
GO

IF DB_ID(N'DbFondos_Lab_UAT') IS NULL
BEGIN
    CREATE DATABASE [DbFondos_Lab_UAT];
    PRINT 'Base de datos DbFondos_Lab_UAT creada.';
END
ELSE
    PRINT 'Base de datos DbFondos_Lab_UAT ya existe.';
GO

USE [DbFondos_Lab_PRD];
GO
IF OBJECT_ID(N'dbo.CtaInversion', N'U') IS NOT NULL
    DROP TABLE dbo.CtaInversion;
GO
CREATE TABLE dbo.CtaInversion (
    Id INT IDENTITY(1,1) PRIMARY KEY,
    Cuenta VARCHAR(30) NOT NULL,
    FechaVencimiento DATE NULL,
    Estado VARCHAR(20) NOT NULL,
    UpdatedAt DATETIME2 NULL
);
GO
WITH nums AS (
    SELECT TOP (250) ROW_NUMBER() OVER (ORDER BY (SELECT NULL)) AS n
    FROM sys.all_objects a CROSS JOIN sys.all_objects b
)
INSERT INTO dbo.CtaInversion (Cuenta, FechaVencimiento, Estado)
SELECT
    'CTA-' + RIGHT('000000' + CAST(n AS VARCHAR(10)), 6),
    CASE WHEN n <= 200 THEN DATEADD(DAY, -n, CAST(GETDATE() AS DATE))
         ELSE DATEADD(DAY, n, CAST(GETDATE() AS DATE)) END,
    CASE WHEN n <= 200 THEN 'VENCIDA' ELSE 'VIGENTE' END
FROM nums;
PRINT 'DbFondos_Lab_PRD: 250 registros cargados (200 vencidos, 50 vigentes).';
GO

USE [DbFondos_Lab_UAT];
GO
IF OBJECT_ID(N'dbo.CtaInversion', N'U') IS NOT NULL
    DROP TABLE dbo.CtaInversion;
GO
CREATE TABLE dbo.CtaInversion (
    Id INT IDENTITY(1,1) PRIMARY KEY,
    Cuenta VARCHAR(30) NOT NULL,
    FechaVencimiento DATE NULL,
    Estado VARCHAR(20) NOT NULL,
    UpdatedAt DATETIME2 NULL
);
GO
WITH nums AS (
    SELECT TOP (250) ROW_NUMBER() OVER (ORDER BY (SELECT NULL)) AS n
    FROM sys.all_objects a CROSS JOIN sys.all_objects b
)
INSERT INTO dbo.CtaInversion (Cuenta, FechaVencimiento, Estado)
SELECT
    'CTA-' + RIGHT('000000' + CAST(n AS VARCHAR(10)), 6),
    CASE WHEN n <= 200 THEN DATEADD(DAY, -n, CAST(GETDATE() AS DATE))
         ELSE DATEADD(DAY, n, CAST(GETDATE() AS DATE)) END,
    CASE WHEN n <= 200 THEN 'VENCIDA' ELSE 'VIGENTE' END
FROM nums;
PRINT 'DbFondos_Lab_UAT: 250 registros cargados (200 vencidos, 50 vigentes).';
GO
